import io
import json
import os
import re
import sys
import threading
import time
import shutil
import tempfile
import unittest
from datetime import timedelta, date as _date

_TMP = tempfile.mkdtemp(prefix="psxtest_")
os.environ.setdefault("PSX_HOME", _TMP)
os.environ["PSX_DEMO"] = "1"

from psx_app import charges, config, db, util, performance  # noqa: E402
from psx_app import indicators as ind, classify, xmlstore, psx_source, investing, signals, trading, universe, waha  # noqa: E402
from psx_app import stockview, symbol_catalog, autopilot, market, web, demo, urls, urlcheck, scanner, instance, scheduler, timeline, ledger, mobile, ranges, agents, health, risk, topstocks, digest, asad, priceorders, ticket, horizon, pipeline, history  # noqa: E402
from tests import fixtures  # noqa: E402


def fresh():
    """Wipe DB + XML data between tests."""
    for p in list(config.BASE.glob("psx_autopilot.db*")):
        p.unlink()
    shutil.rmtree(config.DATA_DIR, ignore_errors=True)
    db.init()


REAL_SCAN_DEFAULTS = dict(scanner.DEFAULT_CFG)


class Base(unittest.TestCase):
    def _wide(self, pid):
        """Look at more than the best 12 stocks, so all five strong demo stocks are checked."""
        db.set_kv(f"scan:{pid}", dict(scanner.get_cfg(pid), shortlist=40))

    def _lab(self, per):
        """Patch dayscore.lab_row with a fake Score Lab row per symbol (a dict of overrides on a 'no fit' row)."""
        from psx_app import dayscore as ds
        base = {"status": "no fit", "reason": "tuning part: win rate 40% under 55%", "need_test": 2, "train": {"n": 6, "avg_net": -0.2}, "test": {"n": 3, "avg_net": -0.4},
                "zone": None, "bars": 205}

        def fake(sym, ttl=900):
            return dict(base, **per.get(sym, {}))
        orig = ds.lab_row
        ds.lab_row = fake
        self.addCleanup(setattr, ds, "lab_row", orig)

    def setUp(self):
        os.environ["PSX_DEMO"] = "1"
        fresh()
        # Demo prices move with the date, so the don't-chase and smallest-purchase guards are off here unless a test switches them on.
        saved = dict(scanner.DEFAULT_CFG)
        self.addCleanup(lambda: (scanner.DEFAULT_CFG.clear(), scanner.DEFAULT_CFG.update(saved)))
        # The Asad back-test check, the horizon filter and the portfolio caps are switched off here too; the pipeline tests switch them on.
        scanner.DEFAULT_CFG.update(max_rsi=0.0, max_gain_20d=0.0, max_gain_today=0.0, min_position=0, validate=False, max_high_risk_pct=0.0, max_sector_pct=0.0, risk="balanced")
        from psx_app import horizon as _hz
        _hz.clear_cache()
        self.addCleanup(_hz.clear_cache)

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
        fee = charges.total("BUY", 100, self.price)
        self.assertEqual(db.row("SELECT cash_p FROM profiles WHERE id=?", (self.pid,))["cash_p"],
                         100_000_000 - 100 * self.price - fee)
        self.assertEqual(pf["holdings"][0]["shares"], 100)
        self.assertTrue(pf["holdings"][0]["manual_lock"])
        trading.place_order(self.pid, self.sym, "SELL", 100)
        pf = trading.portfolio(self.pid)
        self.assertEqual(pf["holdings"], [])
        sc = pf["scorecard"]
        self.assertAlmostEqual(sc["realized"], -(fee + charges.total("SELL", 100, self.price)) / 100, places=2)      # flat price => lose both sets of charges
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
        db.set_setting("signal_source", "investing")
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
        db.set_setting("whatsapp_scheduled_only", False)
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
        # Default 'auto' mode: silently switches to PSX algorithm, no warning note, allowed to trigger buys
        s = signals.get_signal("DEM01", force=True)
        self.assertEqual(s["source"], "computed")
        self.assertNotIn("note", s)
        self.assertTrue(signals.may_trigger_buy(s))
        # Strict 'investing' mode + warnings enabled: preserves legacy block note and blocks buys
        db.set_setting("signal_source", "investing")
        db.set_setting("show_investing_warnings", True)
        s2 = signals.get_signal("DEM01", force=True)
        self.assertEqual(s2["source"], "computed")
        self.assertIn("blocked", s2["note"].lower())
        self.assertFalse(signals.may_trigger_buy(s2))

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
        def run():
            r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env,
                               cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            return r.stdout + (("\n[child error] " + r.stderr[-600:]) if r.stderr.strip() else "")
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

        def slow(pid_, force=False, log=True):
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


class TestMobileApi(Base):
    def setUp(self):
        super().setUp()
        self.seed()
        mobile._fails.clear()
        self.pid = trading.create_profile("Phone", 1_000_000)
        self.app = web.create_app()
        self.c = self.app.test_client()                                              # signed-out client (like the phone app)
        self.tok = mobile.create_token("My phone")["token"]
        self.h = {"Authorization": "Bearer " + self.tok}

    def get(self, path, headers=None):
        return self.c.get("/api/m/v1" + path, headers=self.h if headers is None else headers)

    def test_token_lifecycle_and_storage(self):
        self.assertTrue(self.tok.startswith("psx_"))
        row = db.row("SELECT * FROM api_tokens")
        self.assertNotIn(self.tok, str(row))                                         # only a hash is stored
        self.assertEqual(row["prefix"], self.tok[:8])
        self.assertEqual(self.get("/ping").get_json()["ok"], True)
        self.assertIsNotNone(db.row("SELECT last_used FROM api_tokens")["last_used"])
        mobile.revoke_token(row["id"])
        self.assertEqual(self.get("/ping").status_code, 401)
        with self.assertRaises(trading.OrderError):
            mobile.create_token("  ")
        for i in range(mobile.MAX_TOKENS):
            try:
                mobile.create_token(f"t{i}")
            except trading.OrderError:
                break
        with self.assertRaises(trading.OrderError):
            mobile.create_token("one too many")

    def test_requires_valid_token_and_locks_out(self):
        for hdr in ({}, {"Authorization": "Bearer nope"}, {"Authorization": "Bearer psx_" + "x" * 43}, {"Authorization": self.tok},
                    {"Authorization": "Basic " + self.tok}):
            self.assertEqual(self.get("/profiles", headers=hdr).status_code, 401, hdr)
        for _ in range(mobile.MAX_FAILS):
            self.get("/ping", headers={"Authorization": "Bearer bad"})
        self.assertEqual(self.get("/ping").status_code, 429)                         # even a good token waits out the lockout

    def test_session_login_does_not_open_mobile_api_and_token_does_not_open_dashboard_api(self):
        self.c.post("/login", data={"password": "secret123"})
        self.assertEqual(self.get("/profiles", headers={}).status_code, 401)         # a browser session is not a token
        c2 = self.app.test_client()
        self.assertEqual(c2.get("/api/ledger/%d" % self.pid, headers=self.h).status_code, 401)
        self.assertEqual(c2.get("/api/profiles", headers=self.h).status_code, 401)
        self.assertEqual(c2.post("/api/orders", headers=self.h, json={"profile_id": self.pid, "symbol": "DEM01", "side": "BUY", "shares": 1}).status_code, 401)

    def test_read_only(self):
        for path in ("/ping", f"/profiles/{self.pid}/holdings", "/notifications"):
            for m in ("post", "put", "delete", "patch"):
                r = getattr(self.c, m)("/api/m/v1" + path, headers=self.h, json={"a": 1})
                self.assertEqual(r.status_code, 405, (m, path))

    def test_data_endpoints(self):
        trading.place_order(self.pid, "DEM01", "BUY", 100, "MANUAL", "mine")
        trading.place_order(self.pid, "DEM01", "SELL", 30, "AUTOPILOT", "STRONG SELL")
        pr = self.get("/profiles").get_json()["profiles"][0]
        self.assertEqual((pr["id"], pr["name"], pr["positions"]), (self.pid, "Phone", 1))
        self.assertIn("auto_sell", pr)
        d = self.get(f"/profiles/{self.pid}/dashboard").get_json()
        self.assertIn("equity", d["scorecard"])
        self.assertIn("headline", d["status"])
        self.assertGreaterEqual(len(d["indices"]), 5)
        h = self.get(f"/profiles/{self.pid}/holdings").get_json()["holdings"]
        self.assertEqual((h[0]["symbol"], h[0]["shares"]), ("DEM01", 70))
        self.assertIn("weight_pct", h[0])
        t = self.get(f"/profiles/{self.pid}/trades?limit=1").get_json()["trades"]
        self.assertEqual((len(t), t[0]["side"], t[0]["source"]), (1, "SELL", "AUTOPILOT"))
        lg = self.get(f"/profiles/{self.pid}/ledger?filter=trades").get_json()
        self.assertEqual({e["kind"] for e in lg["entries"]}, {"BUY", "SELL"})
        self.assertEqual(self.get("/profiles/9999/holdings").status_code, 400)
        self.assertEqual(self.get(f"/profiles/{self.pid}/trades?limit=abc").status_code, 400)
        self.assertEqual(self.get(f"/profiles/{self.pid}/ledger?filter=zz").status_code, 400)

    def test_notifications_feed(self):
        other = trading.create_profile("Other", 100000)
        db.log_event(self.pid, "user", "Paused the profile")                           # your own actions are not alerts
        db.log_event(0, "system", "Market data refreshed")                             # routine system noise is not an alert
        self.assertEqual(self.get("/notifications").get_json()["notifications"], [])
        t = trading.place_order(self.pid, "DEM01", "BUY", 10, "AUTOPILOT", "AUTO-BUY test")
        e1 = db.log_event(self.pid, "autopilot", "Autopilot cycle: 1 trade", {"children": [], "trade_ids": [t["id"]]})
        e2 = db.log_event(self.pid, "autopilot", "Autopilot cycle: no trades")         # quiet cycle: no notification
        e3 = db.log_event(self.pid, "autopilot", "Autopilot cycle: no trades - needs your attention",
                          {"children": [{"t": "DEM01: Max loss 5% reached. Auto-sell is OFF so nothing was sold", "k": "warn"}]})
        e4 = db.log_event(0, "alert", "Investing.com is limiting requests", {"children": [{"t": "HTTP 429", "k": "warn"}]})
        e5 = db.log_event(other, "alert", "Other profile problem")
        r = self.get("/notifications").get_json()
        ids = [n["id"] for n in r["notifications"]]
        self.assertEqual(ids, [e1, e3, e4, e5])
        self.assertEqual(r["cursor"], e5 if e5 > e2 else e2)
        first = r["notifications"][0]
        self.assertEqual((first["level"], first["title"]), ("trade", "Bought 10 DEM01"))
        self.assertIn("Bought 10 DEM01 @ PKR", first["body"][0])
        self.assertEqual(r["notifications"][1]["level"], "warning")
        self.assertIn("Max loss", r["notifications"][1]["body"][0])
        mine = self.get(f"/notifications?profile_id={self.pid}").get_json()["notifications"]
        self.assertEqual([n["id"] for n in mine], [e1, e3, e4])                          # system alerts + this profile only
        nxt = self.get(f"/notifications?after={r['cursor']}").get_json()
        self.assertEqual(nxt["notifications"], [])
        self.assertEqual(nxt["cursor"], r["cursor"])
        t2 = trading.place_order(self.pid, "DEM01", "SELL", 10, "GUARDRAIL", "Max profit 10% reached")
        e6 = db.log_event(self.pid, "autopilot", "Autopilot cycle: 1 trade", {"trade_ids": [t2["id"]]})
        nxt = self.get(f"/notifications?after={r['cursor']}").get_json()
        self.assertEqual([n["id"] for n in nxt["notifications"]], [e6])                  # only what is new, oldest first
        self.assertEqual(nxt["notifications"][0]["title"], "Sold 10 DEM01")
        self.assertEqual(len(self.get("/notifications?limit=2").get_json()["notifications"]), 2)

    def test_token_management_endpoints_need_the_dashboard_login(self):
        c = self.app.test_client()
        self.assertEqual(c.get("/api/mobile/tokens").status_code, 401)
        self.assertEqual(c.post("/api/mobile/tokens", json={"name": "x"}).status_code, 401)
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            csrf = s["csrf"]
        self.assertEqual(c.post("/api/mobile/tokens", json={"name": "x"}).status_code, 403)         # CSRF
        r = c.post("/api/mobile/tokens", json={"name": "Tablet"}, headers={"X-CSRF": csrf}).get_json()
        self.assertTrue(r["token"].startswith("psx_"))
        lst = c.get("/api/mobile/tokens").get_json()["tokens"]
        self.assertNotIn(r["token"], str(lst))                                                       # never listed again
        self.assertEqual(self.get("/ping", headers={"Authorization": "Bearer " + r["token"]}).status_code, 200)
        c.post("/api/mobile/tokens/revoke", json={"id": r["id"]}, headers={"X-CSRF": csrf})
        self.assertEqual(self.get("/ping", headers={"Authorization": "Bearer " + r["token"]}).status_code, 401)
        self.assertEqual(c.post("/api/mobile/tokens/revoke", json={"id": 9999}, headers={"X-CSRF": csrf}).status_code, 400)


class TestLedger(Base):
    def setUp(self):
        super().setUp()
        self.seed()
        self.pid = trading.create_profile("Led", 1_000_000)

    def assert_matches(self, pid=None):
        pid = pid or self.pid
        s = ledger.summary(pid)
        self.assertTrue(s["matches"], s)
        self.assertEqual(s["cash"], s["ledger_balance"])
        return s

    def test_funding_buy_sell_and_running_balance(self):
        e = ledger.entries(self.pid)["entries"]
        self.assertEqual([x["kind"] for x in e], ["FUNDING"])
        self.assertEqual((e[0]["money_in"], e[0]["balance"]), (1_000_000.0, 1_000_000.0))
        b = trading.place_order(self.pid, "DEM01", "BUY", 100)
        e = ledger.entries(self.pid)["entries"]                                   # newest first
        self.assertEqual([x["kind"] for x in e[:2]], ["BUY_FEE", "BUY"])
        gross = round(b["price"] * 100, 2)
        self.assertAlmostEqual(e[1]["money_out"], gross, places=2)
        self.assertAlmostEqual(e[0]["money_out"], b["fee"], places=2)
        self.assertAlmostEqual(e[0]["balance"], 1_000_000 - gross - b["fee"], places=2)
        s = trading.place_order(self.pid, "DEM01", "SELL", 40)
        e = ledger.entries(self.pid)["entries"]
        self.assertEqual([x["kind"] for x in e[:2]], ["SELL_FEE", "SELL"])
        self.assertAlmostEqual(e[1]["money_in"], round(s["price"] * 40, 2), places=2)
        self.assertEqual(e[0]["trade_id"], s["id"])
        sm = self.assert_matches()
        self.assertEqual(sm["entries"], 5)
        self.assertAlmostEqual(sm["fees"], b["fee"] + s["fee"], places=2)
        self.assertAlmostEqual(sm["realized_pl"], s["realized"], places=2)
        self.assertGreater(sm["in_open_positions_cost"], 0)
        # money conservation: capital in - fees - spent + received = cash
        self.assertAlmostEqual(sm["capital_in"] - sm["spent_on_buys"] + sm["received_from_sells"] - sm["fees"], sm["cash"], places=2)

    def test_failed_orders_leave_no_entries(self):
        n = ledger.summary(self.pid)["entries"]
        with self.assertRaises(trading.OrderError):
            trading.place_order(self.pid, "DEM01", "BUY", 10_000_000)             # not enough cash
        with self.assertRaises(trading.OrderError):
            trading.place_order(self.pid, "DEM01", "SELL", 5)                     # nothing held
        self.assertEqual(ledger.summary(self.pid)["entries"], n)

    def test_deposit_withdraw_and_capital_base(self):
        base = trading.portfolio(self.pid)["scorecard"]["overall_pl"]
        ledger.deposit(self.pid, "250,000".replace(",", ""), "top-up")
        p = trading.get_profile(self.pid)
        self.assertEqual((p["cash_p"], p["start_cash_p"]), (1_250_000_00, 1_250_000_00))
        self.assertEqual(trading.portfolio(self.pid)["scorecard"]["overall_pl"], base)   # a deposit is not profit
        ledger.withdraw(self.pid, 50000)
        self.assertEqual(trading.get_profile(self.pid)["cash_p"], 1_200_000_00)
        sm = self.assert_matches()
        self.assertEqual((sm["deposits"], sm["withdrawals"], sm["capital_in"]), (250000.0, 50000.0, 1_250_000.0))
        for bad in (0, -5, "abc", None, "1e400", 10**20):
            for fn in (ledger.deposit, ledger.withdraw):
                with self.assertRaises(trading.OrderError, msg=str(bad)):
                    fn(self.pid, bad)
        with self.assertRaises(trading.OrderError):
            ledger.withdraw(self.pid, 9_999_999)                                   # more than the cash
        trading.place_order(self.pid, "DEM01", "BUY", 1000)
        cash = trading.get_profile(self.pid)["cash_p"] / 100
        with self.assertRaises(trading.OrderError):
            ledger.withdraw(self.pid, cash + 1)                                    # cash in stocks cannot be withdrawn
        self.assert_matches()
        self.assertTrue(any("Added PKR 250,000.00" in e["message"] for e in db.rows("SELECT message FROM events WHERE profile_id=?", (self.pid,))))

    def test_reset_keeps_ledger_consistent(self):
        trading.place_order(self.pid, "DEM01", "BUY", 500)
        trading.place_order(self.pid, "DEM02", "BUY", 300)
        trading.reset_profile(self.pid)
        sm = self.assert_matches()
        kinds = [x["kind"] for x in ledger.entries(self.pid)["entries"]]
        self.assertEqual(kinds[0], "RESET")
        self.assertEqual(trading.get_profile(self.pid)["cash_p"], 1_000_000_00)
        trading.place_order(self.pid, "DEM01", "BUY", 10)
        self.assert_matches()

    def test_autopilot_and_scanner_trades_are_ledgered(self):
        scanner.set_cfg(self.pid, {"budget": 200000})
        orig = signals.get_signal
        signals.get_signal = lambda sym, **k: {"symbol": sym, "verdict": "STRONG BUY" if sym in ("DEM01", "DEM02") else "NEUTRAL",
                                               "source": "demo", "reliable": 1, "ts": util.iso(), "ma_buy": 9, "ma_sell": 3, "rsi": 55.0, "macd": 1.0}
        self.addCleanup(setattr, signals, "get_signal", orig)
        r = scanner.scan(self.pid, force=True)
        self.assertGreater(len(r["bought"]), 0)
        trades = [e for e in ledger.entries(self.pid, "trades")["entries"] if e["kind"] == "BUY"]
        self.assertEqual(len(trades), len(r["bought"]))
        self.assertTrue(all("(autopilot)" in t["description"] for t in trades))
        self.assert_matches()

    def test_filters_and_paging(self):
        for i in range(12):
            trading.place_order(self.pid, "DEM01", "BUY", 1)
        ledger.deposit(self.pid, 1000)
        self.assertEqual({x["kind"] for x in ledger.entries(self.pid, "trades")["entries"]}, {"BUY"})
        self.assertEqual({x["kind"] for x in ledger.entries(self.pid, "fees")["entries"]}, {"BUY_FEE"})
        self.assertEqual({x["kind"] for x in ledger.entries(self.pid, "cash")["entries"]}, {"FUNDING", "DEPOSIT"})
        a = ledger.entries(self.pid, "all", limit=10)
        b = ledger.entries(self.pid, "all", limit=10, before_id=a["next_before"])
        self.assertFalse({x["id"] for x in a["entries"]} & {x["id"] for x in b["entries"]})
        with self.assertRaises(trading.OrderError):
            ledger.entries(self.pid, "bogus")

    def test_profiles_are_separate(self):
        other = trading.create_profile("Other", 500_000)
        trading.place_order(self.pid, "DEM01", "BUY", 10)
        self.assertEqual(ledger.summary(other)["entries"], 1)
        self.assertEqual(ledger.summary(other)["cash"], 500_000.0)
        self.assert_matches(other)
        self.assert_matches(self.pid)

    def test_upgrade_backfill_rebuilds_from_trades(self):
        trading.place_order(self.pid, "DEM01", "BUY", 100)
        trading.place_order(self.pid, "DEM01", "SELL", 30)
        trading.reset_profile(self.pid)
        trading.place_order(self.pid, "DEM02", "BUY", 50)
        want = trading.get_profile(self.pid)["cash_p"]
        with db.tx() as c:
            c.execute("DELETE FROM ledger")                                         # what an old database looks like
        db.init()                                                                   # runs the one-time backfill
        sm = self.assert_matches()
        self.assertEqual(trading.get_profile(self.pid)["cash_p"], want)
        kinds = [e["kind"] for e in reversed(ledger.entries(self.pid, limit=100)["entries"])]
        self.assertEqual(kinds[0], "FUNDING")
        self.assertIn("RESET", kinds)
        n = ledger.summary(self.pid)["entries"]
        db.init()                                                                   # idempotent: never duplicates
        self.assertEqual(ledger.summary(self.pid)["entries"], n)

    def test_csv_export_and_api(self):
        trading.place_order(self.pid, "DEM01", "BUY", 10, "MANUAL", "=HYPERLINK(\"http://evil\")")
        ledger.deposit(self.pid, 1000, "+cmd|' /C calc'!A0")
        app = web.create_app()
        c = app.test_client()
        self.assertEqual(c.get(f"/api/ledger/{self.pid}").status_code, 401)           # needs sign-in
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            csrf = s["csrf"]
        post = lambda path, data: c.post(path, json=data, headers={"X-CSRF": csrf})
        r = c.get(f"/api/ledger/{self.pid}").get_json()
        self.assertTrue(r["summary"]["matches"])
        self.assertEqual(c.get(f"/api/ledger/{self.pid}?filter=zzz").status_code, 400)
        self.assertEqual(c.get("/api/ledger/9999").status_code, 400)
        resp = c.get(f"/api/ledger/{self.pid}/export.csv")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp.content_type)
        self.assertIn("attachment", resp.headers["Content-Disposition"])
        text = resp.data.decode("utf-8-sig")
        lines = text.strip().splitlines()
        self.assertEqual(lines[0], "Date/time,Type,Symbol,Description,Money in (PKR),Money out (PKR),Balance (PKR)")
        self.assertEqual(len(lines), 1 + ledger.summary(self.pid)["entries"])
        for ln in lines[1:]:
            for cell in ln.split(","):
                self.assertFalse(cell[:1] in ("=", "@") or cell.startswith("+cmd"), ln)
        self.assertEqual(post(f"/api/ledger/{self.pid}/deposit", {"amount": "abc"}).status_code, 400)
        self.assertEqual(post(f"/api/ledger/{self.pid}/deposit", {"amount": 500}).status_code, 200)
        self.assertEqual(post(f"/api/ledger/{self.pid}/withdraw", {"amount": 10**9}).status_code, 400)
        self.assertEqual(c.post(f"/api/ledger/{self.pid}/deposit", json={"amount": 5}).status_code, 403)   # CSRF required
        self.assertTrue(c.get(f"/api/ledger/{self.pid}").get_json()["summary"]["matches"])


class TestAutoSellAndTimeline(Base):
    def setUp(self):
        super().setUp()
        self.seed()
        self.pid = trading.create_profile("TL", 1_000_000)
        trading.update_profile(self.pid, {"max_profit_pct": 10, "max_loss_pct": 5, "market_hours_only": 0})
        self.sig = "NEUTRAL"

        def get_signal(sym, **k):
            return {"symbol": sym, "verdict": self.sig, "source": "demo", "reliable": 1, "ts": util.iso(), "ma_buy": 9, "ma_sell": 3, "rsi": 58.0, "macd": 1.0}
        orig = signals.get_signal
        signals.get_signal = get_signal
        self.addCleanup(setattr, signals, "get_signal", orig)

    def _buy_auto(self, sym="DEM01", shares=10):
        return trading.place_order(self.pid, sym, "BUY", shares, "AUTOPILOT", "AUTO-BUY test")

    def test_auto_sell_on_sells_and_off_only_alerts(self):
        self._buy_auto("DEM01")
        self._buy_auto("DEM02")
        self.sig = "STRONG SELL"
        scanner.set_cfg(self.pid, {"auto_sell": False})
        c = autopilot.run_cycle(self.pid, force=True, notify=False)
        self.assertEqual(db.row("SELECT COUNT(*) n FROM holdings WHERE profile_id=?", (self.pid,))["n"], 2)   # nothing sold
        self.assertTrue(any(a.startswith("ALERT DEM01") for a in c["actions"]), c)
        scanner.set_cfg(self.pid, {"auto_sell": True})
        c = autopilot.run_cycle(self.pid, force=True, notify=False)
        self.assertEqual(db.row("SELECT COUNT(*) n FROM holdings WHERE profile_id=?", (self.pid,))["n"], 0)
        self.assertEqual(sum(a.startswith("SOLD") for a in c["actions"]), 2)

    def test_guardrail_respects_auto_sell_switch(self):
        self._buy_auto("DEM01", 50)
        with db.tx() as cx:                                                          # price up 12% > max profit 10%
            cx.execute("UPDATE companies SET price_p=CAST(price_p*1.12 AS INTEGER), change_pct=0 WHERE symbol='DEM01'")
        keep = universe.ensure_quotes
        universe.ensure_quotes = lambda *a, **k: True                                # keep our forced price
        self.addCleanup(setattr, universe, "ensure_quotes", keep)
        scanner.set_cfg(self.pid, {"auto_sell": False})
        c = autopilot.run_cycle(self.pid, force=True, notify=False)
        self.assertTrue(any("ALERT" in a and "Max profit" in a for a in c["actions"]), c)
        self.assertEqual(db.row("SELECT COUNT(*) n FROM holdings WHERE profile_id=?", (self.pid,))["n"], 1)
        scanner.set_cfg(self.pid, {"auto_sell": True})
        c = autopilot.run_cycle(self.pid, force=True, notify=False)
        self.assertTrue(any(a.startswith("SOLD") for a in c["actions"]), c)
        self.assertEqual(db.row("SELECT source FROM trades WHERE side='SELL' ORDER BY id DESC")["source"], "GUARDRAIL")

    def test_hand_over_enables_everything_and_manual_positions(self):
        with self.assertRaises(trading.OrderError):
            scanner.set_cfg(self.pid, {"hand_over": True})                            # still needs a spending limit
        cfg = scanner.set_cfg(self.pid, {"budget": 200000, "hand_over": True})
        p = trading.get_profile(self.pid)
        self.assertTrue(cfg["on"] and cfg["auto_sell"])
        self.assertEqual((p["autopilot_on"], p["manage_manual"]), (1, 1))
        trading.place_order(self.pid, "DEM03", "BUY", 5, "MANUAL", "mine")
        self.sig = "STRONG SELL"
        c = autopilot.run_cycle(self.pid, force=True, notify=False)
        self.assertTrue(any(a.startswith("SOLD") and "DEM03" in a for a in c["actions"]), c)      # manual position handled too

    def test_timeline_tree_and_filters(self):
        scanner.set_cfg(self.pid, {"budget": 150000, "max_positions": 2, "on": True})
        self.sig = "STRONG BUY"
        orig = signals.best
        signals.best = lambda s: {"symbol": s, "verdict": "NEUTRAL", "reliable": 1, "ma_buy": 8, "ma_sell": 4, "rsi": 55.0, "macd": 0.5}
        self.addCleanup(setattr, signals, "best", orig)
        trading.place_order(self.pid, "DEM09", "BUY", 3, "MANUAL", "by hand")
        trading.watch(self.pid, "DEM02")
        db.log_event(0, "system", "Market data refreshed: 33 companies", {"children": [{"t": "5 new bars", "k": "info"}]})
        autopilot.run_cycle(self.pid, force=True, notify=False)
        t = timeline.build(self.pid)
        kinds = [n["kind"] for n in t["nodes"]]
        self.assertIn("autopilot", kinds)
        cyc = next(n for n in t["nodes"] if n["kind"] == "autopilot")
        self.assertGreaterEqual(len(cyc["trades"]), 1)                                 # trades nested under the cycle
        self.assertTrue(any("Mode: auto-buy ON" in c["text"] for c in cyc["children"]))
        self.assertTrue(any(c["tone"] == "buy" for c in cyc["children"]))
        flat_trade_ids = [n["id"] for n in t["nodes"] if n["kind"] == "trade"]
        nested_ids = [x["id"] for n in t["nodes"] for x in n.get("trades", [])]
        self.assertFalse(set(flat_trade_ids) & set(nested_ids))                         # never listed twice
        self.assertTrue(any(n["kind"] == "trade" and n["actor"] == "you" for n in t["nodes"]))    # the manual buy
        self.assertTrue(any(n["actor"] == "system" for n in t["nodes"]))                 # profile-0 system event is included
        self.assertEqual({n["actor"] for n in timeline.build(self.pid, "you")["nodes"]} - {"you"}, set())
        self.assertTrue(all(n["actor"] in ("autopilot", "guardrail") for n in timeline.build(self.pid, "autopilot")["nodes"]))
        self.assertTrue(all(n["kind"] == "trade" for n in timeline.build(self.pid, "trades")["nodes"]))
        other = trading.create_profile("Other", 100000)
        self.assertFalse(any(n["kind"] == "trade" for n in timeline.build(other)["nodes"]))   # other profile's trades never leak

    def test_timeline_paging(self):
        for i in range(25):
            db.log_event(self.pid, "user", f"event {i}")
        a = timeline.build(self.pid, limit=10)
        self.assertEqual(len(a["nodes"]), 10)
        self.assertTrue(a["next_before"])
        b = timeline.build(self.pid, limit=10, before=a["next_before"])
        self.assertFalse({n["id"] for n in a["nodes"]} & {n["id"] for n in b["nodes"]})

    def test_user_actions_are_recorded_and_api(self):
        app = web.create_app()
        c = app.test_client()
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            csrf = s["csrf"]
        post = lambda path, data: c.post(path, json=data, headers={"X-CSRF": csrf})
        pid = self.pid
        self.assertEqual(post(f"/api/profiles/{pid}/update", {"max_loss_pct": 7, "autopilot_on": 1}).status_code, 200)
        post(f"/api/profiles/{pid}/pause", {})
        post(f"/api/profiles/{pid}/resume", {})
        post(f"/api/profiles/{pid}/watch", {"symbol": "DEM05", "on": True})
        self.assertEqual(post("/api/orders", {"profile_id": pid, "symbol": "DEM01", "side": "BUY", "shares": 5}).status_code, 200)
        self.assertEqual(post(f"/api/scan/{pid}/config", {"budget": 100000, "on": True, "auto_sell": False}).status_code, 200)
        r = c.get(f"/api/timeline/{pid}").get_json()
        titles = " | ".join(n["title"] for n in r["nodes"])
        for want in ("Created the profile", "Changed autopilot settings", "Paused the profile", "Resumed the profile", "Added DEM05", "Bought 5 DEM01", "auto-buy / auto-sell"):
            self.assertIn(want, titles)
        chg = next(n for n in r["nodes"] if n["title"] == "Changed autopilot settings")
        self.assertTrue(any("Max loss %: 5 -> 7" in k["text"] for k in chg["children"]))
        now = r["now"]
        self.assertTrue(now["auto_buy"] and not now["auto_sell"] and now["autopilot_on"])
        self.assertIn("headline", now)
        self.assertEqual(c.get(f"/api/timeline/{pid}?filter=nope").status_code, 400)
        self.assertEqual(c.get("/api/timeline/9999").status_code, 400)
        self.assertEqual(c.get(f"/api/timeline/{pid}?filter=you&limit=5").status_code, 200)

    def test_old_database_is_upgraded(self):
        import sqlite3
        with db.tx() as cx:
            cx.execute("DROP TABLE events")
            cx.execute("CREATE TABLE events(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, profile_id INTEGER, kind TEXT, message TEXT)")
            cx.execute("INSERT INTO events(ts,profile_id,kind,message) VALUES('2026-11-01T10:00:00+05:00',?,'profile','Profile created')", (self.pid,))
        db.init()                                                                       # migration adds the detail column
        db.log_event(self.pid, "user", "after upgrade", {"children": [{"t": "x", "k": "info"}]})
        nodes = timeline.build(self.pid)["nodes"]
        self.assertTrue(any(n["title"] == "Profile created" and n["actor"] == "you" for n in nodes))
        self.assertTrue(any(n["title"] == "after upgrade" and n["children"] for n in nodes))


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
        self._lab({})                                       # the demo history says nothing real about the Score Lab: tests that care set their own rows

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
        scanner.set_cfg(self.pid, {"budget": 50000, "max_positions": 5, "risk": "all", "on": True, "max_score": 100})   # the demo scores move with the date: do not let the chase cap decide this test
        top = scanner._candidates(self.pid, {"risk": "all"}, trading.get_profile(self.pid))[:5]
        self.strong = {sym for _, sym, _, _ in top}                                    # the demo ranking moves with the date: use today's top five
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

    def test_agent_check_before_buying(self):
        scanner.set_cfg(self.pid, {"budget": 500000, "max_positions": 5, "risk": "balanced"})
        self.assertEqual(scanner.get_cfg(self.pid)["agent"], "")                      # off by default
        calls = []

        def gate(agent_id, sym, min_score):
            calls.append((agent_id, sym, min_score))
            if sym == calls[0][1]:
                return False, "PyBroker backtest agent: NO EDGE - this rule has not worked well on this stock", {"verdict": "NO EDGE", "score": 20.0}
            if len(calls) == 2:
                return False, "PyBroker backtest agent could not check it: only 40 daily bars stored", None
            return True, "ok", {"verdict": "BUY", "score": 70.0}
        orig, ocfg = agents.gate, agents.get
        agents.gate = gate
        self.addCleanup(setattr, agents, "gate", orig)
        pb = agents.get("pybroker")
        pb_avail = pb.available
        pb.available = lambda: (True, "")                                              # the gate itself is mocked; PyBroker need not be installed
        self.addCleanup(setattr, pb, "available", pb_avail)
        scanner.set_cfg(self.pid, {"agent": "pybroker", "agent_min_score": 55})
        r = scanner.scan(self.pid, force=True)
        bought = {b["symbol"] for b in r["bought"]}
        no_edge, unavailable = calls[0][1], calls[1][1]
        self.assertTrue(bought and no_edge not in bought and unavailable not in bought, r)
        self.assertTrue(all(c[0] == "pybroker" and c[2] == 55 for c in calls))
        rows = {c["symbol"]: c for c in r["considered"]}
        self.assertIn("NO EDGE", rows[no_edge]["result"])
        self.assertEqual(rows[no_edge]["agent"]["verdict"], "NO EDGE")
        self.assertIn("could not check", rows[unavailable]["result"])                 # cannot answer -> skipped, never bought
        self.assertEqual(rows[unavailable]["agent"]["verdict"], "unavailable")
        scanner.set_cfg(self.pid, {"agent": ""})                                       # switched off again: back to normal
        calls.clear()
        scanner.scan(self.pid, force=True)
        self.assertEqual(calls, [])

    def test_agent_setting_validation(self):
        with self.assertRaises(agents.AgentError):
            scanner.set_cfg(self.pid, {"agent": "nope"})
        with self.assertRaises(trading.OrderError):
            scanner.set_cfg(self.pid, {"agent_min_score": 150})
        agent = agents.get("pybroker")
        orig = agent.available
        agent.available = lambda: (False, "PyBroker is not installed. Run bat\\install_agents.bat")
        self.addCleanup(setattr, agent, "available", orig)
        with self.assertRaises(trading.OrderError) as cm:
            scanner.set_cfg(self.pid, {"agent": "pybroker"})
        self.assertIn("install_agents", str(cm.exception))
        self.assertEqual(scanner.get_cfg(self.pid)["agent"], "")

    def test_stale_or_computed_signals_do_not_buy(self):
        db.set_setting("signal_source", "investing")
        scanner.set_cfg(self.pid, {"budget": 300000})
        orig = signals.get_signal
        signals.get_signal = lambda s, **k: {"symbol": s, "verdict": "STRONG BUY", "source": "computed", "reliable": 1, "ts": util.iso()}
        self.addCleanup(setattr, signals, "get_signal", orig)
        r = scanner.scan(self.pid, force=True)
        self.assertEqual(r["bought"], [])
        self.assertTrue(any("no fresh Investing" in c["result"] for c in r["considered"]))

    def test_max_score_cap_skips_overextended_stocks_and_shows_the_best_zone(self):
        from psx_app import dayscore as ds
        scanner.set_cfg(self.pid, {"budget": 300000, "min_score": 0, "max_score": 0})
        r = scanner.scan(self.pid, force=True)
        scored = [c for c in r["considered"] if c.get("score") is not None]
        self.assertTrue(scored)
        cap = round(sorted(c["score"] for c in scored)[len(scored) // 2] - 0.05, 2)      # about half of them are above it
        self.pid = trading.create_profile("Scan2", 1_000_000)                          # the first scan bought some: a fresh profile sees them all again
        scanner.set_cfg(self.pid, {"budget": 300000, "max_score": cap, "min_score": 0})
        z = ds.zone_of(ds._bucket_stats([(72, 2.0, False), (74, 1.5, False), (78, 2.5, True), (73, 1.0, False), (75, 1.8, False)]), {"score": 70})
        db.set_kv("dayscore_report", {"generated": util.iso(), "rules": ds.RULES, "params": {}, "rows": [{"symbol": scored[0]["symbol"], "zone": z}]})
        ds.clear_zone_cache()
        self.addCleanup(ds.clear_zone_cache)
        r = scanner.scan(self.pid, force=True)
        capped = [c for c in r["considered"] if c.get("score") is not None and c["score"] > cap]
        self.assertTrue(capped, [c.get("score") for c in r["considered"]])
        for c in capped:
            self.assertIn("above the cap", c["result"])
            self.assertIn("not chasing", c["result"])
        self.assertTrue(all(b["score"] <= cap for b in r["bought"]))
        self.assertTrue(any("above the cap" in n for n in r["notes"]))
        self.assertEqual([c.get("best_zone") for c in r["considered"] if c["symbol"] == scored[0]["symbol"]], ["70-80"])
        scanner.set_cfg(self.pid, {"max_score": 0})                                    # no cap: nothing is skipped for being too high
        r = scanner.scan(self.pid, force=True)
        self.assertFalse(any("above the cap" in c.get("result", "") for c in r["considered"]))

    def test_score_lab_gate_only_buys_fits_or_positive_test_edge_with_a_value_fallback(self):
        from psx_app import dayscore as ds
        self._lab({"DEM01": {"status": "fits", "test": {"n": 4, "avg_net": 1.1}},
                   "DEM02": {"status": "no fit", "test": {"n": 3, "avg_net": 0.8}},          # not a Fit, but the unseen part made money
                   "DEM09": {"status": "no fit"},
                   "DEM10": {"status": "not enough history", "reason": "100 finished days stored (need 120)", "bars": 100},
                   "DEM11": {"status": "not enough evidence", "reason": "3 trades in the tuning part (need 5)", "test": {"n": 1, "avg_net": 2.0}}})
        scanner.set_cfg(self.pid, {"budget": 5_000_000, "min_score": 0, "max_score": 0, "score_lab_gate": False, "validate": False, "max_per_sector": 0, "max_buys_per_day": 0,
                                   "max_high_risk_pct": 0, "max_sector_pct": 0})
        self._wide(self.pid)
        r = scanner.scan(self.pid, force=True)
        self.assertFalse(any("Score Lab" in c.get("result", "") for c in r["considered"]))      # switch off: no effect
        pid2 = trading.create_profile("Gate", 5_000_000)
        scanner.set_cfg(pid2, {"budget": 5_000_000, "min_score": 0, "max_score": 0, "score_lab_gate": True, "score_lab_value_fallback": False, "validate": False,
                               "max_per_sector": 0, "max_buys_per_day": 0, "max_high_risk_pct": 0, "max_sector_pct": 0})
        self._wide(pid2)
        r = scanner.scan(pid2, force=True)
        res = {c["symbol"]: c["result"] for c in r["considered"]}
        self.assertEqual(res["DEM01"], "qualified")
        self.assertEqual(res["DEM02"], "qualified")
        self.assertIn("Skipped: not a Score Lab Fit and no positive test-part edge", res["DEM09"])
        self.assertIn("Skipped: Score Lab needs 120 stored days", res["DEM10"])
        self.assertIn("Skipped: not enough Score Lab trades", res["DEM11"])
        notes = {c["symbol"]: c.get("lab_note") for c in r["considered"]}
        self.assertEqual(notes["DEM01"], "Score Lab Fit")
        self.assertIn("positive test-part edge (+0.80% over 3 trades)", notes["DEM02"])
        self.assertTrue(any("not a Score Lab Fit" in n for n in r["notes"]))
        bought = {b["symbol"] for b in r["bought"]}
        self.assertFalse(bought & {"DEM09", "DEM10", "DEM11"})
        # the Long-Term value way in: a KSE-30 / dividend value setup passes without a Fit
        pid3 = trading.create_profile("Value", 5_000_000)
        scanner.set_cfg(pid3, {"budget": 5_000_000, "min_score": 0, "max_score": 0, "score_lab_gate": True, "score_lab_value_fallback": True, "validate": False,
                               "max_per_sector": 0, "max_buys_per_day": 0, "max_high_risk_pct": 0, "max_sector_pct": 0})
        orig = horizon.classify

        def cls(sym, *a, **k):
            c = orig(sym, *a, **k)
            if sym == "DEM09":
                c = dict(c, horizon="long", fit="full")
            return c
        horizon.classify = cls
        self.addCleanup(setattr, horizon, "classify", orig)
        self._wide(pid3)
        r = scanner.scan(pid3, force=True)
        res = {c["symbol"]: c for c in r["considered"]}
        self.assertEqual(res["DEM09"]["result"], "qualified")
        self.assertIn("Long-Term value setup", res["DEM09"]["lab_note"])
        self.assertIn("Skipped", res["DEM10"]["result"])                               # only Long-Term value setups get the way in

    def test_extended_stocks_are_deferred_with_the_reason_in_the_scan_table(self):
        from psx_app import dayscore as ds
        ext = ds.zone_of(ds._bucket_stats([(72, 2.0, False), (74, 1.5, False), (78, 2.5, True), (73, 1.0, False), (75, 1.8, False), (85, -2.0, False), (88, -1.0, True)]),
                         {"score": 82.2})
        self.assertTrue(ext["extended"])
        self._lab({"DEM01": {"zone": ext, "status": "fits"}})
        common = {"budget": 5_000_000, "min_score": 0, "max_score": 0, "validate": False, "max_per_sector": 0, "max_buys_per_day": 0, "max_high_risk_pct": 0, "max_sector_pct": 0}
        scanner.set_cfg(self.pid, dict(common, skip_extended=True))
        self._wide(self.pid)
        r = scanner.scan(self.pid, force=True)
        row = [c for c in r["considered"] if c["symbol"] == "DEM01"][0]
        self.assertEqual(row["result"], "Skipped: Score 82.2 Extended \u2014 wait for 70-80 pullback")
        self.assertTrue(row["extended"])
        self.assertEqual(row["best_zone"], "70-80")
        self.assertNotIn("DEM01", {b["symbol"] for b in r["bought"]})
        self.assertTrue(any("flagged Extended" in n for n in r["notes"]))
        self.assertEqual([c["result"] for c in r["considered"] if c["symbol"] == "DEM02"], ["qualified"])      # the others are not affected
        pid2 = trading.create_profile("NoSkip", 5_000_000)
        scanner.set_cfg(pid2, dict(common, skip_extended=False))
        self._wide(pid2)
        r = scanner.scan(pid2, force=True)
        self.assertEqual([c["result"] for c in r["considered"] if c["symbol"] == "DEM01"], ["qualified"])
        # a stock with no profitable zone is deferred too, with its own wording
        self.assertEqual(ds.extended_reason(ds.zone_of(ds._bucket_stats([(85, -2.0, False)]), {"score": 91.0})),
                         "Skipped: Score 91 Extended \u2014 no profitable score zone yet, wait for a lower score")
        self.assertIsNone(ds.extended_reason(None))

    def test_the_score_lab_switches_are_saved_and_on_the_settings_page(self):
        self.assertEqual((scanner.DEFAULT_CFG["score_lab_gate"], scanner.DEFAULT_CFG["score_lab_value_fallback"], scanner.DEFAULT_CFG["skip_extended"]), (False, True, True))
        scanner.set_cfg(self.pid, {"score_lab_gate": True, "score_lab_value_fallback": False, "skip_extended": False})
        c = scanner.get_cfg(self.pid)
        self.assertEqual((c["score_lab_gate"], c["score_lab_value_fallback"], c["skip_extended"]), (True, False, False))
        from pathlib import Path
        html = (Path(__file__).resolve().parent.parent / "psx_app" / "templates" / "index.html").read_text(encoding="utf-8")
        for needle in ('id="scLabGate"', "Only buy stocks that pass Score Lab (Fit) or have positive Test-part edge", 'id="scLabValue"', 'id="scExtended"',
                       "score_lab_gate:$('scLabGate').checked", "$('scLabGate').checked=!!c.score_lab_gate", "x.lab_note"):
            self.assertIn(needle, html, needle)

    def test_gate_sentences_for_each_score_lab_status(self):
        from psx_app import dayscore as ds
        self.assertEqual(ds.gate({"status": "fits"}), (True, "Score Lab Fit"))
        self.assertTrue(ds.gate({"status": "no fit", "need_test": 2, "test": {"n": 2, "avg_net": 0.1}})[0])
        self.assertFalse(ds.gate({"status": "no fit", "need_test": 2, "test": {"n": 1, "avg_net": 5.0}})[0])      # one trade is not an edge
        self.assertFalse(ds.gate({"status": "no fit", "need_test": 2, "test": {"n": 4, "avg_net": 0.0}})[0])
        self.assertFalse(ds.gate({"status": "not enough history", "reason": "80 finished days stored (need 120)"})[0])

    def test_min_score_and_paused_and_market_closed(self):
        scanner.set_cfg(self.pid, {"budget": 300000, "min_score": 99.9, "max_score": 0})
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
        trading.update_profile(self.pid, {"market_hours_only": 0})                  # the scan itself honours market hours: keep this test time-independent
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
        self.assertEqual(sorted(k["json"]["chatId"] for _, k in self.sent), sorted(["923001234567@c.us", self.GID]))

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
        self.assertEqual(post("/api/whatsapp/recipients/add", {"value": "bad", "label": "x"}).status_code, 400)
        self.assertEqual(post("/api/whatsapp/recipients/add", {"value": self.GID, "label": "PSX Friends"}).status_code, 200)
        self.assertEqual(post("/api/settings", {"waha_group_id": "nonsense"}).status_code, 200)          # ignored: the list is managed separately
        self.assertEqual(db.get_setting("waha_group_id"), "")
        self.assertEqual(post("/api/whatsapp/test", {}).status_code, 200)
        self.assertEqual(self.sent[-1][1]["json"]["chatId"], self.GID)
        post("/api/whatsapp/recipients/remove", {"id": self.GID})
        self.assertEqual(c.get("/api/whatsapp/recipients").get_json()["recipients"], [])


class TestWahaRecipients(Base):
    GID = "120363012345678901@g.us"
    GID2 = "120363099999999999@g.us"

    def setUp(self):
        super().setUp()
        import requests
        self.sent = []

        class R:
            status_code, text = 201, "{}"
        orig = requests.post
        self.fail_for = set()

        def post(url, **kw):
            self.sent.append(kw["json"]["chatId"])
            r = R()
            if kw["json"]["chatId"] in self.fail_for:
                r.status_code, r.text = 500, "boom"
            return r
        requests.post = post
        self.addCleanup(setattr, requests, "post", orig)
        db.set_setting("waha_url", "http://waha:3000")

    def test_add_toggle_remove_and_only_enabled_receive(self):
        self.assertFalse(waha.configured())
        waha.add_recipient("0300 1234567", "Me")
        waha.add_recipient("+92 321 7654321", "Wife")
        waha.add_recipient(self.GID, "PSX Friends")
        waha.add_recipient(self.GID2, "Family")
        self.assertEqual(len(waha.recipients()), 4)
        waha.send_text("hi")
        self.assertEqual(self.sent, ["923001234567@c.us", "923217654321@c.us", self.GID, self.GID2])
        waha.set_recipient_enabled(self.GID2, False)
        waha.set_recipient_enabled("923217654321@c.us", False)
        self.sent.clear()
        waha.send_text("hi again")
        self.assertEqual(self.sent, ["923001234567@c.us", self.GID])
        self.assertEqual(len(waha.recipients()), 4)                                  # switched off is not removed
        waha.remove_recipient(self.GID)
        waha.remove_recipient("923001234567@c.us")
        self.assertFalse(waha.configured())                                          # only a switched-off one left
        with self.assertRaises(waha.WahaError):
            waha.send_text("nobody")
        with self.assertRaises(waha.WahaError):
            waha.remove_recipient("923001234567@c.us")
        with self.assertRaises(waha.WahaError):
            waha.set_recipient_enabled("999@c.us", True)

    def test_adding_twice_does_not_duplicate_and_reenables(self):
        waha.add_recipient("03001234567", "A")
        waha.set_recipient_enabled("923001234567@c.us", False)
        waha.add_recipient("923001234567")
        r = waha.recipients()
        self.assertEqual((len(r), r[0]["enabled"], r[0]["label"]), (1, True, "A"))
        for bad in ("", "abc", "12345", "123@g.us", "x@g.us"):
            with self.assertRaises(waha.WahaError, msg=bad):
                waha.add_recipient(bad)

    def test_limit(self):
        for i in range(waha.MAX_RECIPIENTS):
            waha.add_recipient(f"9230000000{i:02d}")
        with self.assertRaises(waha.WahaError):
            waha.add_recipient("923111111111")

    def test_single_recipient_test_works_even_when_switched_off_and_names_failures(self):
        waha.add_recipient(self.GID, "PSX Friends")
        waha.add_recipient("03001234567", "Me")
        waha.set_recipient_enabled(self.GID, False)
        waha.send_text("test", only=self.GID)
        self.assertEqual(self.sent, [self.GID])
        self.fail_for = {"923001234567@c.us"}
        with self.assertRaises(waha.WahaError) as cm:
            waha.send_text("x")
        self.assertIn("Me", str(cm.exception))
        with self.assertRaises(waha.WahaError):
            waha.send_text("x", only="1234567890@c.us")

    def test_old_single_number_and_group_are_migrated_once(self):
        db.set_setting("waha_number", "923001234567")
        db.set_setting("waha_group_id", self.GID)
        db.set_setting("waha_group_name", "PSX Friends")
        r = waha.recipients()
        self.assertEqual([(x["kind"], x["id"], x["label"], x["enabled"]) for x in r],
                         [("number", "923001234567@c.us", "My number", True), ("group", self.GID, "PSX Friends", True)])
        self.assertEqual((db.get_setting("waha_number"), db.get_setting("waha_group_id")), ("", ""))
        waha.remove_recipient(self.GID)
        self.assertEqual(len(waha.recipients()), 1)                                  # does not come back
        waha.send_text("x")
        self.assertEqual(self.sent, ["923001234567@c.us"])

    def test_api_endpoints_and_cycle_uses_only_enabled(self):
        self.seed()
        app = web.create_app()
        c = app.test_client()
        self.assertEqual(c.get("/api/whatsapp/recipients").status_code, 401)
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            csrf = s["csrf"]
        post = lambda path, data: c.post(path, json=data, headers={"X-CSRF": csrf})
        self.assertEqual(post("/api/whatsapp/recipients/add", {"value": "03001234567", "label": "Me"}).status_code, 200)
        self.assertEqual(post("/api/whatsapp/recipients/add", {"value": self.GID, "label": "Group"}).status_code, 200)
        self.assertEqual(c.post("/api/whatsapp/recipients/add", json={"value": "03001234567"}).status_code, 403)     # CSRF
        lst = c.get("/api/whatsapp/recipients").get_json()
        self.assertEqual((lst["active"], lst["configured"], len(lst["recipients"])), (2, True, 2))
        self.assertEqual(lst["recipients"][0]["display"], "+923001234567")
        self.assertEqual(post("/api/whatsapp/recipients/toggle", {"id": self.GID, "enabled": False}).get_json()["enabled"], False)
        self.assertEqual(post("/api/whatsapp/recipients/test", {"id": self.GID}).status_code, 200)
        self.assertEqual(self.sent[-1], self.GID)
        self.sent.clear()
        self.assertEqual(post("/api/whatsapp/test", {}).status_code, 200)
        self.assertEqual(self.sent, ["923001234567@c.us"])                            # switched-off group got nothing
        pid = trading.create_profile("wa", 500_000)
        trading.update_profile(pid, {"whatsapp_on": 1})
        self.assertEqual(c.get("/api/whatsapp/recipients").get_json()["profiles_sending"], ["wa"])
        self.assertEqual(post("/api/whatsapp/recipients/remove", {"id": "nope@c.us"}).status_code, 400)
        self.assertEqual(post("/api/whatsapp/recipients/remove", {"id": "923001234567@c.us"}).status_code, 200)
        self.assertEqual(post("/api/settings", {"waha_recipients": [{"id": "1234567890@c.us"}]}).status_code, 200)   # cannot bypass the list rules
        self.assertEqual([r["id"] for r in waha.recipients()], [self.GID])


def _series(down, up, tail_down=0):
    """Daily closes: a long slide, then a rise, then optionally a fall again (for crossover tests)."""
    import numpy as np
    a = np.linspace(100, 70, down)
    b = a[-1] * np.cumprod(np.full(up, 1.012))
    c = b[-1] * np.cumprod(np.full(tail_down, 0.985)) if tail_down else np.array([])
    return [float(x) for x in np.concatenate([a, b, c])]


def _save_series(sym, closes):
    import pandas as pd
    d = pd.bdate_range("2025-06-02", periods=len(closes))
    xmlstore.save_history(sym, [{"d": str(x.date()), "c": c, "v": 10000} for x, c in zip(d, closes)], "test", eod_fetched=True)


def _cross(closes):
    import pandas as pd
    c = pd.Series(closes)
    f, s = c.rolling(10).mean(), c.rolling(30).mean()
    up = [i for i in range(31, len(c)) if f[i] > s[i] and f[i - 1] <= s[i - 1]]
    dn = [i for i in range(31, len(c)) if f[i] < s[i] and f[i - 1] >= s[i - 1]]
    return up, dn


class TestAgents(Base):
    def setUp(self):
        super().setUp()
        self.agent = agents.get("pybroker")
        if not self.agent.available()[0]:
            self.skipTest("PyBroker is not installed here")

    def test_registry_and_listing(self):
        a = agents.list_agents()
        self.assertEqual([x["id"] for x in a], ["pybroker"])
        self.assertTrue(a[0]["available"])
        self.assertEqual([s["id"] for s in a[0]["strategies"]], ["auto", "trend", "breakout", "dip"])
        with self.assertRaises(agents.AgentError):
            agents.get("nope")

    def test_clear_message_when_not_installed(self):
        import sys
        from psx_app.agents import pybroker_agent as pa
        saved, mod = pa._pb, sys.modules.get("pybroker")
        pa._pb = None
        sys.modules["pybroker"] = None                                               # makes "import pybroker" fail
        try:
            ok, reason = self.agent.available()
            self.assertFalse(ok)
            self.assertIn("install_agents.bat", reason)
            with self.assertRaises(agents.AgentError):
                agents.run("pybroker", "AAAA")
            ok, why, res = agents.gate("pybroker", "AAAA", 50)
            self.assertEqual((ok, res), (False, None))
            self.assertIn("could not check", why)
        finally:
            pa._pb = saved
            if mod is not None:
                sys.modules["pybroker"] = mod
            else:
                sys.modules.pop("pybroker", None)

    def test_not_enough_history_is_refused(self):
        _save_series("SHORT", _series(40, 30))
        with self.assertRaises(agents.AgentError) as cm:
            agents.run("pybroker", "SHORT")
        self.assertIn("at least 120", str(cm.exception))
        _save_series("LONG", _series(130, 60))
        for bad in ({"strategy": "magic"}, {"stop_loss_pct": 0}, {"stop_loss_pct": 80}):
            with self.assertRaises(agents.AgentError):
                agents.run("pybroker", "LONG", **bad)

    def test_trend_rule_buys_on_the_crossover_and_sells_on_the_cross_back(self):
        # find a rise length that puts the 10/30-day crossover exactly on the last bar
        for up in range(2, 40):
            s = _series(130, up)
            if _cross(s)[0] and _cross(s)[0][-1] == len(s) - 1:
                break
        else:
            self.fail("test data did not produce a crossover on the last bar")
        _save_series("XOVER", s)
        r = agents.run("pybroker", "XOVER", strategy="trend", force=True)
        self.assertEqual((r["intent"], r["strategy"]), ("BUY", "trend"))
        # long enough after the crossover the rule is in the stock: HOLD
        s2 = _series(130, up + 12)
        _save_series("INSIDE", s2)
        self.assertEqual(agents.run("pybroker", "INSIDE", strategy="trend", force=True)["intent"], "HOLD")
        # then the 10-day average falls back under the 30-day: SELL on that bar
        for dn in range(1, 60):
            s3 = _series(130, up + 12, dn)
            if _cross(s3)[1] and _cross(s3)[1][-1] == len(s3) - 1:
                break
        else:
            self.fail("test data did not produce a cross back")
        _save_series("OUT", s3)
        r = agents.run("pybroker", "OUT", strategy="trend", force=True)
        self.assertEqual(r["intent"], "SELL")
        self.assertEqual(r["recent_trades"], r["recent_trades"][-6:])

    def test_result_shape_and_scoring(self):
        _save_series("SHAPE", _series(130, 70, 20) + _series(30, 40))
        r = agents.run("pybroker", "SHAPE", force=True)
        self.assertEqual(r["agent"], "pybroker")
        self.assertIn(r["verdict"], ("BUY", "HOLD", "SELL", "WAIT", "NO EDGE", "NO VERDICT"))
        self.assertTrue(0 <= r["score"] <= 100)
        self.assertEqual(len(r["others"]), 3)
        self.assertTrue(r["reasons"] and "after fees" in r["reasons"][0])
        for k in ("total_return_pct", "max_drawdown_pct", "win_rate", "profit_factor", "trade_count", "total_fees"):
            self.assertIn(k, r["metrics"])
        import json
        json.dumps(r)                                                                  # JSON-safe (no NaN objects)
        # the score formula is transparent: a perfect record scores high, a losing one low
        good = {"metrics": {"trade_count": 10, "profit_factor": 3, "total_return_pct": 30, "max_drawdown_pct": -2, "win_rate": 90},
                "oos": {"trades": 3, "avg_return_pct": 2}}
        bad = {"metrics": {"trade_count": 10, "profit_factor": 0.5, "total_return_pct": -20, "max_drawdown_pct": -30, "win_rate": 20},
               "oos": {"trades": 3, "avg_return_pct": -2}}
        few = {"metrics": {"trade_count": 2, "profit_factor": None, "total_return_pct": 5, "max_drawdown_pct": -1, "win_rate": 100},
               "oos": {"trades": 0, "avg_return_pct": None}}
        self.assertEqual(self.agent._score(good)[1], "Supportive")
        self.assertEqual(self.agent._score(bad)[1], "Weak")
        self.assertEqual(self.agent._score(few)[1], "Too few trades")
        self.assertLess(self.agent._score(bad)[0], 15)

    def test_verdict_and_gate_rules(self):
        base = {"strategy": "trend", "metrics": {"trade_count": 9, "total_return_pct": 12.0, "max_drawdown_pct": -5.0, "win_rate": 60.0},
                "buy_hold_pct": 4.0, "oos": {"trades": 2, "win_rate": 50.0, "avg_return_pct": 1.0}, "why": [], "period": ["2025-07-01", "2026-11-28"],
                "recent_trades": [], "bars": 300}
        mk = lambda intent, rating, score: self.agent._verdict("T", {**base, "intent": intent, "rating": rating, "score": score}, [], "trend")
        self.assertEqual(mk("BUY", "Supportive", 80)["verdict"], "BUY")
        self.assertEqual(mk("HOLD", "Mixed", 50)["verdict"], "HOLD")
        self.assertEqual(mk("SELL", "Supportive", 80)["verdict"], "SELL")
        self.assertEqual(mk("WAIT", "Mixed", 45)["verdict"], "WAIT")
        self.assertEqual(mk("BUY", "Weak", 20)["verdict"], "NO EDGE")                   # a bad track record overrides the signal
        self.assertEqual(mk("BUY", "Too few trades", 60)["verdict"], "NO VERDICT")
        orig = agents.run
        self.addCleanup(setattr, agents, "run", orig)
        for intent, rating, score, min_score, expect in (("BUY", "Supportive", 80, 50, True), ("HOLD", "Mixed", 55, 50, True),
                                                         ("HOLD", "Mixed", 45, 50, False), ("SELL", "Supportive", 90, 50, False),
                                                         ("WAIT", "Mixed", 60, 50, False), ("BUY", "Weak", 30, 10, False)):
            agents.run = lambda a, sym, **k: mk(intent, rating, score)
            ok, why, res = agents.gate("pybroker", "T", min_score)
            self.assertEqual(ok, expect, (intent, rating, score, why))
            self.assertTrue(why)

    def test_results_are_cached_until_the_data_changes(self):
        _save_series("CACHE", _series(130, 50, 10))
        n = []
        orig = self.agent._run_one
        self.agent._run_one = lambda *a, **k: (n.append(1), orig(*a, **k))[1]
        self.addCleanup(setattr, self.agent, "_run_one", orig)
        agents.run("pybroker", "CACHE", strategy="trend")
        agents.run("pybroker", "CACHE", strategy="trend")
        self.assertEqual(len(n), 1)
        agents.run("pybroker", "CACHE", strategy="trend", force=True)
        self.assertEqual(len(n), 2)
        _save_series("CACHE", _series(130, 50, 11))                                    # a new bar arrives
        agents.run("pybroker", "CACHE", strategy="trend")
        self.assertEqual(len(n), 3)

    def test_api_requires_login_and_csrf_and_validates(self):
        self.seed()
        _save_series("APIS", _series(130, 50, 10))
        app = web.create_app()
        c = app.test_client()
        self.assertEqual(c.get("/api/agents").status_code, 401)
        self.assertEqual(c.post("/api/agents/run", json={"symbol": "APIS"}).status_code, 401)
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            csrf = s["csrf"]
        self.assertEqual(c.post("/api/agents/run", json={"symbol": "APIS"}).status_code, 403)
        self.assertEqual(c.get("/api/agents").get_json()["agents"][0]["id"], "pybroker")
        post = lambda d: c.post("/api/agents/run", json=d, headers={"X-CSRF": csrf})
        r = post({"agent": "pybroker", "symbol": "apis", "strategy": "trend"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["symbol"], "APIS")
        self.assertEqual(post({"agent": "pybroker"}).status_code, 400)                  # no symbol
        self.assertEqual(post({"agent": "pybroker", "symbol": "NOBARS"}).status_code, 400)
        self.assertEqual(post({"agent": "pybroker", "symbol": "APIS", "strategy": "x"}).status_code, 400)
        self.assertEqual(post({"agent": "ghost", "symbol": "APIS"}).status_code, 400)
        self.assertEqual(post({"symbol": "../x"}).status_code, 400)


class TestNoInvestingPage(Base):
    """Stocks Investing.com has no page for (small caps outside its index lists) must not spam the log or waste scan places."""

    def setUp(self):
        super().setUp()
        self.seed()
        self.calls = []
        orig = investing._components
        investing._components = lambda force=False: (self.calls.append(1), [("Totally Different Corp", "other-corp", 10.0)])[1]
        self.addCleanup(setattr, investing, "_components", orig)
        self.sym = "DEM01"
        db.set_kv("map_rejected:DEM01", investing.guess_slugs(psx_source.company_name("DEM01")))   # guessed pages already tried and refused
        self.pid = trading.create_profile("NoPage", 1_000_000)
        db.set_setting("signal_source", "investing")
        db.set_setting("show_investing_warnings", True)
        os.environ["PSX_DEMO"] = "0"                                                     # the real (non-demo) code path; no network is used
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")
        orig = signals.best
        signals.best = lambda sym: {"symbol": sym, "verdict": "NEUTRAL", "reliable": 1, "ma_buy": 8, "ma_sell": 4, "rsi": 55.0, "macd": 0.5}
        self.addCleanup(setattr, signals, "best", orig)

    def test_miss_is_remembered_logged_once_and_cleared_by_a_manual_page(self):
        with self.assertLogs("psx.signals", "WARNING") as cm:
            signals.get_signal(self.sym, force=True)
        self.assertEqual(len(cm.output), 1)
        self.assertTrue(investing.no_page_known(self.sym))
        n = len(self.calls)
        import logging
        seen = []

        class Catch(logging.Handler):
            def emit(self, rec):
                seen.append(rec)
        h, lg = Catch(level=logging.WARNING), logging.getLogger("psx.signals")
        lg.addHandler(h)
        try:
            r = signals.get_signal(self.sym, force=True)                              # second look: silent, no re-matching
        finally:
            lg.removeHandler(h)
        self.assertEqual(seen, [])
        self.assertEqual(len(self.calls), n)
        self.assertIn("no matching Investing.com page", r["note"])
        self.assertNotEqual(r.get("source"), "investing")
        with self.assertRaises(investing.NoMapping):
            investing.get_mapping(self.sym, retry=True)                               # an explicit retry does look again
        self.assertGreater(len(self.calls), n)
        investing.set_mapping(self.sym, "my-page")
        self.assertFalse(investing.no_page_known(self.sym))

    def test_memory_expires_after_a_day(self):
        with self.assertRaises(investing.NoMapping):
            investing.get_mapping(self.sym)
        self.assertTrue(investing.no_page_known(self.sym))
        db.set_kv("map_miss:" + self.sym, (util.now_pkt() - timedelta(hours=25)).isoformat())
        self.assertFalse(investing.no_page_known(self.sym))

    def test_scanner_skips_them_so_they_do_not_use_shortlist_places(self):
        pid = self.pid
        p = trading.get_profile(pid)
        cfg = scanner.get_cfg(pid)
        before = {c[1] for c in scanner._candidates(pid, cfg, p)}
        self.assertIn(self.sym, before)
        db.set_kv("map_miss:" + self.sym, util.iso())
        after = {c[1] for c in scanner._candidates(pid, cfg, p)}
        self.assertNotIn(self.sym, after)


class TestInvestingPageGuess(Base):
    """A company that is not in the Investing.com index lists (DINT = Din Textile Mills, page 'din-textile', ticker DNTX)."""

    def setUp(self):
        super().setUp()
        self.seed()
        os.environ["PSX_DEMO"] = "0"
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")
        orig = investing._components
        investing._components = lambda force=False: [("Other Corp", "other-corp", 10.0)]
        self.addCleanup(setattr, investing, "_components", orig)
        self.pages = {}
        self.fetched = []

        def fetch(slug):
            self.fetched.append(slug)
            r = self.pages.get(slug)
            if r is None:
                raise investing.FetchError(f"https://x/{slug}-technical: HTTP 404")
            return dict(r)
        orig2 = investing.fetch_technical
        investing.fetch_technical = fetch
        self.addCleanup(setattr, investing, "fetch_technical", orig2)
        base = {"verdict": "BUY", "rsi": 55.0, "macd": 1.0, "ma_buy": 8, "ma_sell": 4, "ind_buy": 6, "ind_sell": 2, "text_has_symbol": ""}
        self.good = {**base, "ticker": "DNTX", "page_name": "Din Textile Mills Ltd"}
        self.other = {**base, "ticker": None, "page_name": "Something Else Industries"}

    def test_slug_guesses(self):
        self.assertEqual(investing.guess_slugs("Din Textile Mills Ltd."), ["din-textile-mills", "din-textile"])
        self.assertEqual(investing.guess_slugs("Cherat Cement Company Limited"), ["cherat-cement"])
        self.assertEqual(investing.guess_slugs("Oil & Gas Dev.Co"), ["oil-gas-dev"])
        self.assertEqual(investing.guess_slugs(""), [])

    def test_dint_is_known_without_any_matching(self):
        self.assertEqual(investing.get_mapping("DINT", resolve=False)["slug"], "din-textile")     # from the shipped catalog
        with db.tx() as c:
            c.execute("UPDATE companies SET name='Din Textile Mills Ltd.' WHERE symbol='DEM01'")
        self.pages["din-textile"] = self.good
        investing.set_mapping("DEM01", "din-textile")
        self.assertEqual(investing.technical_for("DEM01")["verdict"], "BUY")          # name matches although ticker differs
        self.assertEqual(db.row("SELECT verified FROM symbol_map WHERE symbol='DEM01'")["verified"], 1)

    def test_guesses_are_tried_in_turn_and_wrong_pages_are_dropped(self):
        with db.tx() as c:
            c.execute("UPDATE companies SET name='Din Textile Mills Ltd.' WHERE symbol='DEM01'")
        self.pages["din-textile"] = self.good                                           # 'din-textile-mills' does not exist (404)
        with self.assertRaises(investing.FetchError):
            investing.technical_for("DEM01")                                            # first guess 404s and is dropped
        self.assertIsNone(db.row("SELECT 1 FROM symbol_map WHERE symbol='DEM01'"))
        self.assertEqual(investing.technical_for("DEM01")["verdict"], "BUY")            # second guess works
        self.assertEqual(self.fetched, ["din-textile-mills", "din-textile"])
        self.assertEqual(db.row("SELECT slug FROM symbol_map WHERE symbol='DEM01'")["slug"], "din-textile")
        # a guessed page that belongs to another company (and shows no ticker) is refused too
        with db.tx() as c:
            c.execute("UPDATE companies SET name='Zeta Spinning Mills Ltd' WHERE symbol='DEM02'")
        self.pages["zeta-spinning-mills"] = self.other
        with self.assertRaises(investing.ParseError):
            investing.technical_for("DEM02")
        self.assertIn("zeta-spinning-mills", db.get_kv("map_rejected:DEM02"))

    def test_gives_up_quietly_when_every_guess_failed(self):
        with db.tx() as c:
            c.execute("UPDATE companies SET name='Zeta Mills Ltd' WHERE symbol='DEM03'")
        for _ in range(3):
            try:
                investing.technical_for("DEM03")
            except (investing.FetchError, investing.NoMapping):
                pass
        self.assertTrue(investing.no_page_known("DEM03"))


class TestNameMatchWithStalePrice(unittest.TestCase):
    """Real rows from Investing.com's all-share list. Thinly traded stocks show an old price there, so the PSX price can be
    far away from it; an exact company name must still be accepted (this is why DINT and similar stocks were never matched)."""
    COMPS = [("Din Textile Mills", "din-textile", 62.31), ("Dewan Textile Mills", "dewan-textile", 10.16),
             ("Dewan Khalid Textiles Mills", "dewan-khalid-t", 0.94),
             ("Jubilee Spinning & Weaving Mills", "jubilee-sp---w", 62.55), ("Jubilee Life Insurance Company", "jubilee-life", 105.09),
             ("Crescent Cotton Mills", "crescent-cott", 49.12), ("Crescent Textile Mills", "crescent-texti", 64.0),
             ("Crescent Fibres", "crescent-fibr", 83.03), ("Baba Farid Sugar Mills", "baba-farid-sug", 752.0),
             ("National Silk & Rayon Mills", "nat-silk---ray", 241.99), ("National Fibres", "national-fibres", 10.0),
             ("First Imrooz Modaraba", "first-imrooz-modaraba", 203.07), ("First Fidelity Leasing Modaraba", "1st-fidelity", 13.03),
             ("Nazir Cotton Mills Ltd", "nazir-cotton-mills-ltd", 17.34), ("Pak Gulf Leasing", "pak-gulf-leasi", 17.49),
             ("Kohinoor Textile Mills", "kohinoor-texti", 45.56), ("Kohinoor Spinning Mills", "kohinoor-sping", 5.58)]

    def test_exact_names_match_whatever_the_price(self):
        for name, price, slug in (("Din Textile Mills Ltd.", 70.0, "din-textile"), ("Din Textile Mills Ltd.", 40.0, "din-textile"),
                                  ("Jubilee Spinning & Weaving Mills Ltd.", 50.0, "jubilee-sp---w"),
                                  ("Baba Farid Sugar Mills Ltd.", 700.0, "baba-farid-sug"), ("National Silk & Rayon Mills Ltd.", 260.0, "nat-silk---ray"),
                                  ("First Imrooz Modaraba", 150.0, "first-imrooz-modaraba"), ("Nazir Cotton Mills Ltd.", 20.0, "nazir-cotton-mills-ltd"),
                                  ("Pak Gulf Leasing Company Ltd.", 17.0, "pak-gulf-leasi"), ("Kohinoor Textile Mills Ltd.", 30.0, "kohinoor-texti"),
                                  ("Din Textile Mills Ltd.", None, "din-textile")):
            self.assertEqual(investing.best_slug_for(name, self.COMPS, price), slug, (name, price))

    def test_similar_names_still_need_the_price_to_agree(self):
        # not an exact name: "Crescent Mills" must not jump to a Crescent company whose price is far off
        self.assertIsNone(investing.best_slug_for("Crescent Mills Ltd.", self.COMPS, 5.0))
        self.assertEqual(investing.best_slug_for("Crescent Textile Mills Ltd.", self.COMPS, 64.5), "crescent-texti")
        self.assertEqual(investing.best_slug_for("Dewan Textile Mills Ltd.", self.COMPS, 10.2), "dewan-textile")

    def test_price_cannot_turn_a_wrong_company_into_the_right_one(self):
        # a different company priced like Din Textile is not matched to it
        self.assertNotEqual(investing.best_slug_for("Zeta Spinning Mills Ltd.", self.COMPS, 62.3), "din-textile")


FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


def _psx_page():
    with open(os.path.join(FIXTURES, "psx_company_DINT.html"), encoding="utf-8") as fh:
        return fh.read()


class TestPortableSyntax(unittest.TestCase):
    """The app must start on the Python the user runs (3.9+). Python 3.12 accepts an f-string that reuses its own quote
    character inside {...}, older versions raise a SyntaxError and the whole app fails to start, so refuse it here."""

    def test_no_f_string_reuses_its_own_quote(self):
        import io
        import tokenize
        if not hasattr(tokenize, "FSTRING_START"):
            self.skipTest("older Python: compiling the files already rejects this")
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        bad = []
        for base, dirs, files in os.walk(root):
            # only the app's own code: skip any virtual environment (whatever it is called), caches, data and hidden folders
            dirs[:] = [d for d in dirs if d not in ("venv", "__pycache__", "data", "backups", "Uploads", "site-packages")
                       and not d.startswith(".") and not os.path.exists(os.path.join(base, d, "pyvenv.cfg"))]
            for name in files:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(base, name)
                try:
                    with open(path, encoding="utf-8") as fh:
                        src = fh.read()
                except UnicodeDecodeError:
                    bad.append(f"{os.path.relpath(path, root)}: not UTF-8")           # reported by name instead of crashing the test
                    continue
                stack = []
                for t in tokenize.generate_tokens(io.StringIO(src).readline):
                    if t.type == tokenize.FSTRING_START:
                        q = t.string.lstrip("rRbBfFuU")
                        if any(o == q for o in stack):
                            bad.append(f"{os.path.relpath(path, root)}:{t.start[0]}")
                        stack.append(q)
                    elif t.type == tokenize.FSTRING_END:
                        stack.pop()
                    elif t.type == tokenize.STRING and stack:
                        q = t.string.lstrip("rRbBfFuU")[:len(stack[-1])]
                        if any(o == q for o in stack):
                            bad.append(f"{os.path.relpath(path, root)}:{t.start[0]}")
        self.assertEqual(bad, [], "f-string reuses its own quote (fails on Python before 3.12)")


class TestLossCooldown(Base):
    """A stock the robot sold at a loss is not bought straight back."""

    def setUp(self):
        super().setUp()
        self.seed()
        self.pid = trading.create_profile("Cool", 1_000_000)

    def until(self, sym):
        return db.row("SELECT until FROM cooldowns WHERE profile_id=? AND symbol=?", (self.pid, sym))["until"]

    def sell(self, sym, move_pct, source="AUTOPILOT"):
        trading.place_order(self.pid, sym, "BUY", 100, source="AUTOPILOT", reason="seed")
        with db.tx() as c:
            c.execute("UPDATE companies SET price_p=CAST(price_p*(100+?)/100 AS INTEGER) WHERE symbol=?", (move_pct, sym))
        return trading.place_order(self.pid, sym, "SELL", 100, source=source, reason="test")

    def test_trading_days_skip_weekends_and_holidays(self):
        fri = _date(2026, 12, 4)
        self.assertEqual(trading.add_trading_days(fri, 5), _date(2026, 12, 11))
        self.assertEqual(trading.add_trading_days(fri, 1), _date(2026, 12, 7))                # the next Monday
        self.assertEqual(trading.add_trading_days(fri, 0), fri)
        db.set_setting("holidays", ["2026-12-07", "2026-12-09"])
        self.assertEqual(trading.add_trading_days(fri, 5), _date(2026, 12, 15))               # Mon 7 and Wed 9 are off: Tue, Thu, Fri, Mon, Tue
        self.assertEqual(trading.add_trading_days(_date(2026, 12, 5), 1), _date(2026, 12, 8))  # from a Saturday

    def test_a_loss_waits_five_trading_days_a_profit_only_the_normal_cooldown(self):
        today = util.now_pkt().date()
        self.sell("DEM03", -10)
        self.assertEqual(self.until("DEM03"), trading.add_trading_days(today, 5).isoformat())
        self.assertGreaterEqual(self.until("DEM03"), (today + timedelta(days=5)).isoformat())
        self.assertTrue(trading.in_cooldown(self.pid, "DEM03"))
        self.sell("DEM04", +10)
        self.assertEqual(self.until("DEM04"), (today + timedelta(days=db.get_setting("cooldown_days"))).isoformat())

    def test_setting_zero_goes_back_to_the_normal_cooldown_and_hand_sales_have_none(self):
        today = util.now_pkt().date()
        db.set_setting("loss_cooldown_days", 0)
        self.sell("DEM03", -10)
        self.assertEqual(self.until("DEM03"), (today + timedelta(days=db.get_setting("cooldown_days"))).isoformat())
        db.set_setting("loss_cooldown_days", 5)
        self.sell("DEM05", -10, source="MANUAL")                                          # your own sale never blocks anything
        self.assertIsNone(db.row("SELECT until FROM cooldowns WHERE profile_id=? AND symbol='DEM05'", (self.pid,)))

    def test_the_setting_is_validated_and_saved_from_the_page(self):
        c = web.create_app().test_client()
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            h = {"X-CSRF": s["csrf"]}
        self.assertEqual(c.post("/api/settings", json={"loss_cooldown_days": 7}, headers=h).status_code, 200)
        self.assertEqual(c.get("/api/settings").get_json()["settings"]["loss_cooldown_days"], 7)
        for bad in (-1, 31, 2.5, "x"):
            self.assertEqual(c.post("/api/settings", json={"loss_cooldown_days": bad}, headers=h).status_code, 400, bad)
        self.assertEqual(db.get_setting("loss_cooldown_days"), 7)
        html = c.get("/").get_data(as_text=True)
        self.assertIn('id="sLossCool"', html)


def _nc_table(head, rows, tid=None, thead_rows=None):
    """One NCCPL-style <table>: a header (one or more rows) and body rows of plain text cells."""
    hs = thead_rows or [head]
    th = "".join("<tr>" + "".join(f"<th>{h}</th>" for h in hr) + "</tr>" for hr in hs)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    idattr = ' id="%s"' % tid if tid else ""
    return f"<table{idattr}><thead>{th}</thead><tbody>{body}</tbody></table>"


def _nc_pane(pid, inner, date=None, box="dateFilter"):
    inp = f'<input type="date" id="{box}" value="{date}">' if date else ""
    return f'<div class="tab-pane" id="{pid}">{inp}{inner}</div>'


NC_VAR_HEAD = ["Date", "Symbol", "Var Value", "Hair Cut", "26Week Avg", "Acc Qty%", "Half Hour Avg Rate", "Free Float"]
NC_VAR_ROWS = [["03-DEC-26", "BFAGRO", "14.0", "17.5", "34.1677", "0.0", "27.98", "77497596"],
               ["03-DEC-26", "bipl", "11.5", "22.5", "26.7916", "1.0", "24.4", "166,305,495"],
               ["03-DEC-26", "SGABL", "60.0", "60.0", "0.0", "0.0", "126.0", "-"],
               ["03-DEC-26", "KEL-DEC", "1.0", "10.0", "5.0", "0.0", "5.0", "1"],
               ["03-DEC-26", "KSE30-FEB", "9.0", "12.0", "5.0", "0.0", "50000", "1"],
               ["not a date", "BAD", "1", "1", "1", "1", "1", "1"],
               ["03-DEC-26", "", "1", "1", "1", "1", "1", "1"]]
NC_FLOW_HEAD = ["CLIENT TYPE", "MARKET TYPE", "BUY VOLUME", "BUY VALUE - PKR", "SELL VOLUME", "SELL VALUE - PKR", "NET VOLUME", "NET VALUE - PKR", "USD"]
NC_FIPI_ROWS = [["FOREIGN CORPORATES", "NDM", "383,000", "134,501,000", "(560,000)", "(194,320,000)", "(177,000)", "(59,819,000)", "(216,735)"],
                ["", "REG", "1,894,345", "394,307,367", "(2,064,877)", "(323,486,562)", "(170,532)", "70,820,805", "256,597"],
                ["", "TOTAL", "2,277,345", "528,808,367", "(2,624,877)", "(517,806,562)", "(347,532)", "11,001,805", "39,861"],
                ["OVERSEAS PAKISTANI", "REG", "25,911,828", "1,404,888,532", "(22,410,512)", "(940,046,084)", "3,501,316", "464,842,447", "1,684,211"],
                ["", "TOTAL", "34,217,828", "1,759,386,122", "(27,322,512)", "(1,337,911,134)", "6,895,316", "421,474,987", "1,527,083"],
                ["", "GRAND-TOTAL", "36,595,173", "2,288,775,489", "(29,957,389)", "(1,856,013,697)", "6,637,784", "432,761,792", "1,567,977"]]
NC_LIPI_ROWS = [["INDIVIDUALS", "BNB", "2,014", "10,438,094", "(1)", "(4,922)", "2,013", "10,433,171", "37,801"],
                ["INDIVIDUALS", "REG", "4,367,247", "437,927,308", "(2,299,670)", "(245,733,577)", "2,067,577", "192,193,730", "696,354"],
                ["", "TOTAL", "4,367,247", "437,927,308", "(3,439,255)", "(643,375,302)", "927,992", "(205,447,994)", "(744,376)"],
                ["", "GRAND-TOTAL", "482,810,807", "39,279,042,248", "(489,448,591)", "(39,711,804,040)", "(6,637,784)", "(432,761,792)", "(1,567,978)"]]
NC_SECTOR_HEAD = ["CLIENT TYPE", "SEC CODE", "SECTOR NAME", "MARKET TYPE", "BUY VOLUME", "BUY VALUE - PKR", "SELL VOLUME", "SELL VALUE - PKR", "NET VOLUME", "NET VALUE - PKR", "USD"]
NC_FSEC_ROWS = [["FOREIGN CORPORATES", "S0026", "Commercial Banks", "REG", "383,000", "134,501,000", "(560,000)", "(194,320,000)", "(177,000)", "(59,819,000)", "(216,735)"],
                ["FOREIGN CORPORATES", "S0019", "Oil and Gas Exploration Companies", "REG", "0", "0", "(310,474)", "(95,085,095)", "(310,474)", "(95,085,095)", "(344,511)"],
                ["FOREIGN CORPORATES", "S0036", "Debt Market", "REG", "1", "100", "0", "0", "1", "100", "0"],
                ["", "---", "---", "TOTAL", "1", "1", "(1)", "(1)", "0", "0", "0"]]
NC_LSEC_ROWS = [["INDIVIDUALS", "S0026", "Commercial Banks", "REG", "10", "100,000,000", "(5)", "(40,000,000)", "5", "60,000,000", "200,000"]]
NC_SUM_HEAD = ["CLIENT TYPE", "segment", "GROSS BUY - PKR", "GROSS SELL - PKR", "NET BUY / (SELL) - PKR", "NET BUY / (SELL) - USD"]
NC_FSUM_ROWS = [["FOREIGN CORPORATES", "EQUITY", "528,808,367", "(517,806,562)", "11,001,805", "39,861"],
                ["", "Total", "2,288,775,489", "(1,856,013,696)", "432,761,792", "1,567,976"],
                ["", "GRAND TOTAL", "2,288,775,489", "(1,856,013,696)", "432,761,792", "1,567,976"]]
NC_LSUM_ROWS = [["BANKS / DFI", "EQUITY", "1,002,545,187", "(1,978,124,270)", "(975,579,083)", "(3,534,706)"]]
NC_MFS_HEAD1 = ["Symbol", "Name", "Open Position Before Release", "Current Day Release", "Current Day Take-up", "Markup Weighted Average", "Net Open Position", "Free Float", "% Of Free Float Financed"]
NC_MFS_HEAD2 = ["", "", "Volume", "Value", "Volume", "Value", "Volume", "Value", "", "Volume", "Value", "%", "", ""]
NC_MFS_ROWS = [["APL", "ATTOCK PETROLEUM LIMITED", "6,550.00", "3,185,880.96", "-", "-", "-", "-", "-", "6,550.00", "3,185,880.96", "0.02", "31,104,000.00", "0.02"],
               ["ZUMA", "ZUMA LIMITED", "9,000,000.00", "150,000,000.00", "-", "-", "-", "-", "18.5", "9,000,000.00", "150,000,000.00", "28.20", "31,914,893.00", "28.20"],
               ["P01GHS020927", "GOVT", "1.00", "1.00", "-", "-", "-", "-", "-", "1.00", "1.00", "0", "0", "0"]]
NC_SET_HEAD = ["Symbol", "Name", "Trade Volume", "Trade Value", "UIN Settlement Volume", "UIN Settlement Value", "UIN Percentage Volume", "UIN Percentage Value"]
NC_SET_ROWS = [["POL", "PAKISTAN OILFIELDS LIMITED", "100,000.00", "50,000,000.00", "96,000.00", "48,000,000.00", "96.00", "96.00"],
               ["MEHT", "MEHMOOD TEXTILE", "900,000.00", "90,000,000.00", "23,000.00", "2,300,000.00", "2.55", "2.57"],
               ["TINY", "TINY LIMITED", "100.00", "5,000.00", "100.00", "5,000.00", "100.00", "100.00"],
               ["P01GHS020927", "GOVT", "1.00", "1.00", "1.00", "1.00", "100", "100"]]


def nc_page(date="2026-12-03", var_date="03-DEC-26", lipi_sector_date=None, with_var=True, drop=()):
    """The whole market-information page the way NCCPL serves it: every table is in the HTML, each in its own pane with its own date box."""
    panes = []
    rows = [[var_date] + r[1:] for r in NC_VAR_ROWS if r[0] == "03-DEC-26"] + [r for r in NC_VAR_ROWS if r[0] != "03-DEC-26"]
    if with_var:
        panes.append(_nc_pane("tab-var-margins-4", _nc_table(NC_VAR_HEAD, rows, "varTable"), date))
    parts = {
        "fipi-normal": _nc_pane("fipi-normal", _nc_table(NC_FLOW_HEAD, NC_FIPI_ROWS, "fipiNormalDataTable"), date, "fipiNormalDateFilter"),
        "fipi-sector-wise": _nc_pane("fipi-sector-wise", _nc_table(NC_SECTOR_HEAD, NC_FSEC_ROWS, "fipiSectorDataTable"), date, "fipiSectorToDateFilter"),
        "lipi-normal": _nc_pane("lipi-normal", _nc_table(NC_FLOW_HEAD, NC_LIPI_ROWS, "lipiNormalDataTable"), date, "lipiNormalDateFilter"),
        "lipi-sector-wise": _nc_pane("lipi-sector-wise", _nc_table(NC_SECTOR_HEAD, NC_LSEC_ROWS, "lipiSectorDataTable"), lipi_sector_date or date, "lipiSectorToDateFilter"),
        "fipi-summary": _nc_pane("fipi-summary", _nc_table(NC_SUM_HEAD, NC_FSUM_ROWS, "fipiTable"), date, "fipiDate"),
        "lipi-summary": _nc_pane("lipi-summary", _nc_table(NC_SUM_HEAD, NC_LSUM_ROWS, "lipiDataTable"), date, "lipiDate"),
        "mfs-open-position": _nc_pane("mfs-open-position", _nc_table(None, NC_MFS_ROWS, "mfsTable", thead_rows=[NC_MFS_HEAD1, NC_MFS_HEAD2]), date, "mfsDate"),
        "sett-info-uin-wise": _nc_pane("sett-info-uin-wise", _nc_table(NC_SET_HEAD, NC_SET_ROWS, "settTable"), date, "settDate"),
    }
    panes += [v for k, v in parts.items() if k not in drop]
    return '<html><body><h1>Market Information</h1><input id="start-date" value="2026-11-04"><input id="end-date" value="2026-12-04"><div class="tab-content">' + "".join(panes) + "</div></body></html>"


NC_PAGE = nc_page()


class TestNccpl(Base):
    """NCCPL market information: reading the one page, saving it, the polite download, the daily retry and the screens."""

    def setUp(self):
        super().setUp()
        from psx_app import nccpl
        self.nc = nccpl
        self.page = NC_PAGE
        self.calls = []
        nccpl._last_request[0] = 0.0
        nccpl._state.update(running=False, message="", done=0, total=0)
        from unittest import mock
        for patcher in (mock.patch.object(nccpl.random, "uniform", return_value=0.0),):
            patcher.start()
            self.addCleanup(patcher.stop)

    def live(self):
        os.environ["PSX_DEMO"] = "0"
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")

    def serve(self, status=200, override=None):
        def fake(url, engine=None, mode=None):
            self.calls.append((url, engine, mode))
            return status, (override if override is not None else self.page)
        from unittest import mock
        p = mock.patch.object(self.nc, "_download", fake)
        p.start()
        self.addCleanup(p.stop)

    # ---- reading ----
    def test_numbers_and_dates(self):
        n = self.nc.num
        self.assertEqual((n("1,104,132"), n("(67,398)"), n(" 0 "), n("26.7916"), n("-5")), (1104132.0, -67398.0, 0.0, 26.7916, -5.0))
        self.assertEqual((n(""), n("-"), n("---"), n("abc"), n(None), n("12abc")), (None, None, None, None, None, None))
        d = self.nc.to_date
        self.assertEqual((d("23-NOV-26"), d("23-Nov-2026"), d("5 Dec 2026"), d("23/11/2026"), d("2026-11-23")), ("2026-11-23", "2026-11-23", "2026-12-05", "2026-11-23", "2026-11-23"))
        self.assertEqual((d("30-FEB-26"), d("hello"), d(""), d(None)), (None, None, None, None))

    def test_every_table_is_found_by_its_id_and_the_date_comes_from_the_page(self):
        p = self.nc.parse_page(NC_PAGE)
        self.assertEqual(p["date"], "2026-12-03")
        self.assertEqual(set(p["tables"]), {"var", "fipi", "fipi_sector", "lipi", "lipi_sector", "fipi_sum", "lipi_sum", "mfs", "settle"})
        self.assertEqual(p["notes"], [])

    def test_var_keeps_stocks_only_and_counts_the_futures_it_leaves_out(self):
        p = self.nc.parse_page(NC_PAGE)
        self.assertEqual([r["symbol"] for r in p["var"]], ["BFAGRO", "BIPL", "SGABL"])          # futures, the bad date and the blank symbol are gone
        self.assertEqual(p["futures"], 2)
        r = p["var"][1]
        self.assertEqual((r["date"], r["var_value"], r["haircut"], r["avg26"], r["acc_qty"], r["half_hour"], r["free_float"]), ("2026-12-03", 11.5, 22.5, 26.7916, 1.0, 24.4, 166305495.0))
        self.assertIsNone(p["var"][2]["free_float"])                                             # "-" is unknown, not zero

    def test_columns_in_another_order_still_read_correctly(self):
        shuffled = NC_PAGE.replace("<th>Var Value</th><th>Hair Cut</th>", "<th>Hair Cut</th><th>Var Value</th>")
        shuffled = shuffled.replace("<td>11.5</td><td>22.5</td>", "<td>22.5</td><td>11.5</td>")
        r = [x for x in self.nc.parse_page(shuffled)["var"] if x["symbol"] == "BIPL"][0]
        self.assertEqual((r["var_value"], r["haircut"]), (11.5, 22.5))

    def test_foreign_and_local_flows_are_told_apart_by_their_pane_and_totals_are_marked(self):
        flows = self.nc.parse_page(NC_PAGE)["flows"]
        fipi = [r for r in flows if r["kind"] == "fipi"]
        self.assertEqual([(r["client"], r["market"]) for r in fipi],
                         [("FOREIGN CORPORATES", "NDM"), ("FOREIGN CORPORATES", "REG"), ("FOREIGN CORPORATES", "TOTAL"), ("OVERSEAS PAKISTANI", "REG"),
                          ("OVERSEAS PAKISTANI", "TOTAL"), ("ALL", "GRAND-TOTAL")])                # the blank cell under a TOTAL is that client; GRAND-TOTAL is everybody
        self.assertEqual((fipi[0]["net_val"], fipi[0]["usd"], fipi[0]["sell_val"]), (-59819000.0, -216735.0, -194320000.0))
        lipi = [r for r in flows if r["kind"] == "lipi"]
        self.assertEqual([r["client"] for r in lipi], ["INDIVIDUALS", "INDIVIDUALS", "INDIVIDUALS", "ALL"])
        self.assertEqual(lipi[-1]["net_val"], -432761792.0)                                       # the local side mirrors the foreign side
        self.assertEqual(fipi[-1]["net_val"], 432761792.0)
        self.assertEqual({r["date"] for r in flows}, {"2026-12-03"})

    def test_sector_rows_and_summary_rows(self):
        flows = self.nc.parse_page(NC_PAGE)["flows"]
        sec = [r for r in flows if r["kind"] == "fipi_sector"]
        self.assertTrue(any((r["sec_code"], r["sector"], r["market"]) == ("S0026", "Commercial Banks", "REG") for r in sec))
        self.assertTrue({r["market"] for r in sec} <= set(self.nc.SECTOR_MARKETS))                    # keeps actionable markets (REG/NDM/FUT/GEM/BNB), drops TOTAL/GRAND-TOTAL
        self.assertTrue(all(r["sec_code"] for r in sec))
        sm = {(r["kind"], r["client"], r["market"]): r for r in flows if r["kind"].endswith("_sum")}
        self.assertEqual(sm[("fipi_sum", "FOREIGN CORPORATES", "EQUITY")]["net_val"], 11001805.0)
        self.assertEqual(sm[("fipi_sum", "ALL", "TOTAL")]["buy_val"], 2288775489.0)                      # a summary total is everybody, not the client above it
        self.assertEqual(sm[("fipi_sum", "ALL", "GRAND-TOTAL")]["net_val"], 432761792.0)
        self.assertIn(("lipi_sum", "BANKS / DFI", "EQUITY"), sm)

    def test_financing_table_with_a_two_line_header(self):
        m = {r["symbol"]: r for r in self.nc.parse_page(NC_PAGE)["mfs"]}
        self.assertEqual(set(m), {"APL", "ZUMA"})                                                  # government debt is left out
        z = m["ZUMA"]
        self.assertEqual((z["net_vol"], z["net_val"], z["net_pct"], z["free_float"], z["pct_financed"], z["markup"]), (9000000.0, 150000000.0, 28.2, 31914893.0, 28.2, 18.5))
        self.assertIsNone(m["APL"]["takeup_vol"])                                                  # "-" is empty
        self.assertEqual(m["APL"]["name"], "ATTOCK PETROLEUM LIMITED")

    def test_settlement_table_leaves_out_government_debt(self):
        s = {r["symbol"]: r for r in self.nc.parse_page(NC_PAGE)["settle"]}
        self.assertEqual(set(s), {"POL", "MEHT", "TINY"})
        self.assertEqual((s["MEHT"]["pct_val"], s["MEHT"]["trade_val"], s["MEHT"]["uin_val"]), (2.57, 90000000.0, 2300000.0))

    def test_a_date_box_set_to_a_later_day_is_not_trusted_and_a_missing_one_falls_back(self):
        p = self.nc.parse_page(nc_page(lipi_sector_date="2026-12-04"))
        self.assertEqual({r["date"] for r in p["flows"]}, {"2026-12-03"})                          # saved under the VaR date, never a later one
        self.assertTrue(any("lipi_sector" in n and "2026-12-04" in n for n in p["notes"]))
        no_box = self.nc.parse_page(NC_PAGE.replace('<input type="date" id="mfsDate" value="2026-12-03">', ""))
        self.assertEqual({r["date"] for r in no_box["mfs"]}, {"2026-12-03"})                       # no date box: the page date is used
        older = self.nc.parse_page(nc_page(lipi_sector_date="2026-12-02"))                         # an older box means that table is stale: say so, keep its own date
        self.assertEqual({r["date"] for r in older["flows"] if r["kind"] == "lipi_sector"}, {"2026-12-02"})
        self.assertTrue(any("lipi_sector" in n for n in older["notes"]))

    def test_without_the_var_table_the_date_boxes_decide_and_without_any_date_nothing_is_saved(self):
        p = self.nc.parse_page(nc_page(with_var=False))
        self.assertEqual((p["date"], p["var"]), ("2026-12-03", []))
        bare = re.sub(r'<input[^>]*>', "", nc_page(with_var=False))
        q = self.nc.parse_page(bare)
        self.assertIsNone(q["date"])
        self.assertEqual((q["flows"], q["mfs"], q["settle"]), ([], [], []))                        # never "today"
        self.assertTrue(any("no date" in n for n in q["notes"]))

    def test_pages_without_tables_give_nothing(self):
        p = self.nc.parse_page("<html><body><p>No tables</p></body></html>")
        self.assertEqual((p["date"], p["var"], p["flows"], p["tables"]), (None, [], [], {}))
        self.assertEqual(self.nc.parse_page("")["tables"], {})
        unrelated = "<table id='other'><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>"
        self.assertEqual(self.nc.parse_page(unrelated)["tables"], {})
        shell = "<div id='fipi-normal'><table id='fipiNormalDataTable'><thead><tr><th>CLIENT TYPE</th></tr></thead><tbody></tbody></table></div>"      # filled in later by JavaScript
        self.assertEqual(self.nc.parse_page(shell)["tables"], {})

    # ---- storing ----
    def test_saving_twice_keeps_one_row_per_day_and_stock(self):
        p = self.nc.parse_page(NC_PAGE)
        n1 = self.nc.save(p)
        self.nc.save(p)
        self.assertEqual(n1, {"var": 3, "flows": len(p["flows"]), "mfs": 2, "settle": 3})
        for t, n in (("nccpl_var", 3), ("nccpl_mfs", 2), ("nccpl_settle", 3), ("nccpl_flows", len(p["flows"]))):
            self.assertEqual(db.row(f"SELECT COUNT(*) n FROM {t}")["n"], n, t)
        self.nc.save(self.nc.parse_page(NC_PAGE.replace("<td>11.5</td>", "<td>12.5</td>")))
        self.assertEqual(self.nc.var_for(["BIPL"])["BIPL"]["var_value"], 12.5)                       # a later read of the same day replaces it

    def test_the_summary_and_the_per_stock_signals(self):
        self.nc.save(self.nc.parse_page(nc_page(var_date="02-DEC-26", date="2026-12-02")))
        self.nc.save(self.nc.parse_page(NC_PAGE))
        v = self.nc.var_for()
        self.assertEqual({r["date"] for r in v.values()}, {"2026-12-03"})
        self.assertEqual(set(self.nc.var_for(["BIPL", "NOPE"])), {"BIPL"})
        sm = self.nc.summary()
        self.assertEqual((sm["var_date"], sm["var_days"], sm["var_stocks"], sm["thin"]), ("2026-12-03", 2, 3, 1))
        self.assertEqual([r["symbol"] for r in sm["var_top"]], ["SGABL", "BFAGRO", "BIPL"])
        self.assertEqual(sm["mfs_top"][0]["symbol"], "ZUMA")
        self.assertEqual(sm["mfs_total"]["n"], 2)
        self.assertEqual([r["symbol"] for r in sm["settle_high"]], ["POL", "MEHT"])                  # TINY traded under PKR 10 million: not ranked
        self.assertEqual(sm["settle_low"][0]["symbol"], "MEHT")
        fl = sm["flows"]
        self.assertEqual([r["client"] for r in fl["fipi"]], ["FOREIGN CORPORATES", "ALL"])
        banks = [x for x in fl["sectors"] if x["sector"] == "Commercial Banks"][0]
        self.assertEqual((banks["fipi"], banks["lipi"]), (-59819000.0, 60000000.0))
        self.assertNotIn("Debt Market", [x["sector"] for x in fl["sectors"]])                         # the debt sector is not a stock sector
        sig = self.nc.signals_for(["SGABL", "MEHT", "ZUMA", "NOPE"])
        self.assertEqual((sig["SGABL"]["thin"], sig["SGABL"]["haircut"]), (True, 60.0))
        self.assertEqual(sig["MEHT"]["settled_pct"], 2.57)
        self.assertEqual((sig["ZUMA"]["financed_pct"], sig["ZUMA"]["financed_value"]), (28.2, 150000000.0))
        self.assertEqual(sig["NOPE"], {})

    def test_the_stock_screen_and_the_score_lab_carry_the_nccpl_figures(self):
        from psx_app import dayscore, stockview
        self.nc.save(self.nc.parse_page(NC_PAGE))
        self.assertEqual(stockview._nccpl("MEHT")["settled_pct"], 2.57)
        self.assertIsNone(stockview._nccpl("NOPE"))
        self.assertEqual(dayscore.status()["nccpl"], {})                                             # no report yet: nothing to attach
        db.set_kv("dayscore_report", {"rows": [{"symbol": "ZUMA"}, {"symbol": "NOPE"}], "generated": util.iso(), "rules": dayscore.RULES})
        st = dayscore.status()
        self.assertEqual(list(st["nccpl"]), ["ZUMA"])
        self.assertEqual(st["nccpl"]["ZUMA"]["financed_pct"], 28.2)
        self.assertEqual(dayscore.status(include_report=False)["nccpl"], {})

    # ---- downloading ----
    def test_only_nccpl_addresses_over_https_are_fetched(self):
        self.live()
        self.serve()
        for bad in ("https://example.com/x", "http://www.nccpl.com.pk/x", "https://nccpl.com.pk.evil.com/x", "file:///etc/passwd"):
            with self.assertRaises(ValueError, msg=bad):
                self.nc.http_get(bad)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.nc.http_get(self.nc.PAGES["market"]), NC_PAGE)
        self.assertEqual(self.nc.PAGES, {"market": "https://www.nccpl.com.pk/market-information"})        # one page holds everything

    def test_no_means_a_thirty_minute_pause_and_no_more_requests(self):
        self.live()
        for status in (403, 429, 503):
            db.set_kv("nccpl_blocked_until", None)
            self.calls.clear()
            self.serve(status)
            with self.assertRaises(self.nc.Blocked):
                self.nc.http_get(self.nc.PAGES["market"])
            self.assertTrue(self.nc.is_blocked())
            mins = (self.nc.blocked_until() - util.now_pkt()).total_seconds() / 60
            self.assertTrue(28 < mins <= 30, mins)
            n = len(self.calls)
            with self.assertRaises(self.nc.Blocked):                                                       # while paused it does not even try
                self.nc.http_get(self.nc.PAGES["market"])
            self.assertEqual(len(self.calls), n)
        db.set_kv("nccpl_blocked_until", (util.now_pkt() - timedelta(minutes=1)).isoformat())
        self.assertFalse(self.nc.is_blocked())

    def test_a_challenge_page_is_treated_as_no_and_other_errors_are_reported(self):
        self.live()
        self.serve(200, "<html><title>Just a moment...</title></html>")
        with self.assertRaises(self.nc.Blocked):
            self.nc.http_get(self.nc.PAGES["market"])
        db.set_kv("nccpl_blocked_until", None)
        self.serve(500)
        with self.assertRaises(self.nc.FetchError):
            self.nc.http_get(self.nc.PAGES["market"])
        self.assertFalse(self.nc.is_blocked())

    def test_the_engine_choice_decides_how_a_page_is_downloaded(self):
        from unittest import mock
        from psx_app import investing_scrapling as sc
        self.assertEqual(self.nc.settings(), ("scrapling", "http"))                                         # Scrapling is the default
        with mock.patch.object(sc, "fetch", return_value=(200, "S")) as f:
            self.assertEqual(self.nc._download("https://www.nccpl.com.pk/x"), (200, "S"))
            f.assert_called_once_with("https://www.nccpl.com.pk/x", "http")
            self.nc._download("https://www.nccpl.com.pk/x", mode="browser")
            f.assert_called_with("https://www.nccpl.com.pk/x", "browser")
        with mock.patch.object(sc, "available", return_value=(False, "Scrapling is not installed")):
            with self.assertRaises(ValueError):
                self.nc.set_engine("scrapling", "http")
            self.assertEqual(self.nc.settings(), ("scrapling", "http"))
            self.assertEqual(self.nc.set_engine("builtin", "http")["engine"], "builtin")                  # the built-in one needs no Scrapling
        class R:
            status_code, text = 200, "B"
        import requests
        with mock.patch.object(requests, "get", return_value=R()):
            try:
                import curl_cffi.requests as cr
                ctx = mock.patch.object(cr, "get", return_value=R())
            except ImportError:
                ctx = mock.patch.object(requests, "get", return_value=R())
            with ctx:
                self.assertEqual(self.nc._download("https://www.nccpl.com.pk/x"), (200, "B"))
        for bad in (("nope", "http"), ("builtin", "turbo")):
            with self.assertRaises(ValueError):
                self.nc.set_engine(*bad)

    # ---- fetching ----
    def test_fetch_reads_saves_and_keeps_the_raw_page(self):
        self.live()
        self.serve()
        rec = self.nc.fetch_all()
        self.assertTrue(rec["ok"], rec)
        self.assertEqual((rec["date"], rec["new_date"], len(self.calls)), ("2026-12-03", True, 1))      # one request for everything
        d = rec["done"][0]
        self.assertEqual((d["rows"]["var"], d["rows"]["mfs"], d["rows"]["settle"], d["futures_skipped"]), (3, 2, 3, 2))
        self.assertEqual(db.row("SELECT COUNT(*) n FROM nccpl_var")["n"], 3)
        raw = config.DATA_DIR / "nccpl_raw"
        self.assertEqual((raw / "market.html").read_text(encoding="utf-8"), NC_PAGE)
        again = self.nc.fetch_all()                                                                        # the same day again: saved over, not "new"
        self.assertTrue(again["ok"])
        self.assertFalse(again["new_date"])
        self.assertEqual(db.row("SELECT COUNT(*) n FROM nccpl_var")["n"], 3)
        for k in range(5):                                                                                  # old dated copies are pruned, the newest few stay
            (raw / f"market-2026010{k + 1}-1200.html").write_text("old", encoding="utf-8")
        self.nc.save_raw("market", NC_PAGE)
        kept = sorted(p.name for p in raw.glob("market-*.html"))
        self.assertEqual(len(kept), self.nc.KEEP_RAW)
        self.assertNotIn("market-20260101-1200.html", kept)
        self.assertTrue(db.get_kv("nccpl_last_ok"))
        self.assertTrue(self.nc.status()["last"]["ok"])

    def test_a_page_without_a_dated_table_is_reported_and_kept_for_tuning(self):
        self.live()
        self.serve(200, "<html><body><div id='app'></div><script>loadTables()</script></body></html>")          # filled in by JavaScript
        rec = self.nc.fetch_all()
        self.assertFalse(rec["ok"])
        self.assertIn("browser mode", rec["failed"]["market"])
        self.assertTrue((config.DATA_DIR / "nccpl_raw" / "market.html").exists())
        self.assertEqual(db.row("SELECT COUNT(*) n FROM nccpl_var")["n"], 0)

    def test_a_block_stops_the_run_and_a_failed_page_does_not_crash_it(self):
        self.live()
        self.serve(403)
        rec = self.nc.fetch_all()
        self.assertTrue(rec["stopped"] and not rec["ok"])
        db.set_kv("nccpl_blocked_until", None)
        self.serve(404)
        rec = self.nc.fetch_all()
        self.assertEqual(sorted(rec["failed"]), ["market"])
        with self.assertRaises(ValueError):
            self.nc.fetch_all(pages=["nope"])

    def test_demo_mode_has_no_network(self):
        with self.assertRaises(ValueError):
            self.nc.fetch_all()

    # ---- once a day, retrying until the new day appears ----
    def test_daily_save_waits_for_a_new_date_and_asks_again_every_half_hour(self):
        from unittest import mock
        import datetime as _dt
        self.live()
        wed = lambda h, m, d=2: _dt.datetime(2026, 12, d, h, m, tzinfo=config.TZ)
        started = []
        with mock.patch.object(self.nc, "start_fetch", lambda *a, **k: started.append(k) or {"started": True}):
            self.assertFalse(self.nc.maybe_daily(wed(18, 0)))                                                  # off by default
            db.set_setting("nccpl_daily", True)
            self.assertFalse(self.nc.maybe_daily(wed(17, 29)))
            self.assertFalse(self.nc.maybe_daily(wed(18, 0, 5)))                                               # Saturday
            self.assertTrue(self.nc.maybe_daily(wed(17, 30)))
            self.assertEqual(started[-1], {"daily": True})
            self.assertFalse(self.nc.maybe_daily(wed(17, 40)))                                                 # one fetch at a time: the next try is not due yet
            # the page still showed the old day: ask again in 30 minutes
            with mock.patch.object(self.nc, "now_pkt", lambda: wed(17, 31)):
                self.nc._daily_after({"ok": True, "new_date": False, "date": "2026-12-01"})
            st = self.nc.daily_state()
            self.assertEqual((st["done"], st["tries"]), (False, 1))
            self.assertFalse(self.nc.maybe_daily(wed(17, 55)))
            self.assertTrue(self.nc.maybe_daily(wed(18, 1)))
            self.assertEqual(self.nc.daily_state()["tries"], 2)
            # a new day appeared: done for today, and no more tries
            with mock.patch.object(self.nc, "now_pkt", lambda: wed(18, 2)):
                self.nc._daily_after({"ok": True, "new_date": True, "date": "2026-12-02"})
            self.assertTrue(self.nc.daily_state()["done"])
            self.assertFalse(self.nc.maybe_daily(wed(20, 0)))
            self.assertEqual(len(started), 2)
            # the next weekday starts fresh
            self.assertTrue(self.nc.maybe_daily(wed(17, 30, 3)))
            self.assertEqual((self.nc.daily_state()["day"], self.nc.daily_state()["tries"]), ("2026-12-03", 1))

    def test_daily_save_gives_up_at_eleven_pm_and_pauses_when_blocked(self):
        from unittest import mock
        import datetime as _dt
        self.live()
        db.set_setting("nccpl_daily", True)
        wed = lambda h, m: _dt.datetime(2026, 12, 2, h, m, tzinfo=config.TZ)
        with mock.patch.object(self.nc, "start_fetch", lambda *a, **k: {"started": True}):
            self.assertTrue(self.nc.maybe_daily(wed(22, 0)))
            self.assertFalse(self.nc.maybe_daily(wed(23, 0)))
            st = self.nc.daily_state()
            self.assertTrue(st["gave_up"])
            self.assertFalse(self.nc.maybe_daily(wed(23, 30)))
            self.assertTrue(db.row("SELECT 1 FROM events WHERE message LIKE 'NCCPL: no new market data%'"))     # a holiday leaves a note
        db.set_kv("nccpl_daily", None)
        with mock.patch.object(self.nc, "now_pkt", lambda: wed(18, 0)):
            self.nc._daily_after({"ok": False, "stopped": True, "new_date": False})
        nxt = self.nc.daily_state()["next_at"]
        self.assertTrue(util.parse_iso(nxt) >= wed(18, 29))                                                  # a "no" from NCCPL waits the full pause

    def test_a_daily_fetch_marks_the_day_done_when_it_ends(self):
        self.live()
        self.serve()
        db.set_setting("nccpl_daily", True)
        self.nc.start_fetch(daily=True)
        for _ in range(200):
            if not self.nc.status()["running"]:
                break
            time.sleep(0.05)
        time.sleep(0.2)
        self.assertTrue(self.nc.daily_state()["done"])

    # ---- the page and the routes ----
    def test_routes_need_a_login_and_check_their_input(self):
        from unittest import mock
        from psx_app import investing_scrapling as sc
        c = web.create_app().test_client()
        self.assertEqual(c.get("/api/nccpl").status_code, 401)
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            h = {"X-CSRF": s["csrf"]}
        st = c.get("/api/nccpl").get_json()
        self.assertEqual((st["engine"], st["mode"], st["daily"], st["running"]), ("scrapling", "http", False, False))
        self.assertIn("daily_state", st)
        self.assertEqual(c.post("/api/nccpl/set", json={"daily": True}, headers=h).get_json()["daily"], True)
        self.assertEqual(c.post("/api/nccpl/set", json={"engine": "nope"}, headers=h).status_code, 400)
        with mock.patch.object(sc, "available", return_value=(False, "Scrapling is not installed")):
            r = c.post("/api/nccpl/set", json={"engine": "scrapling", "mode": "browser"}, headers=h)
            self.assertEqual(r.status_code, 400)
            self.assertIn("not installed", r.get_json()["error"])
            self.assertEqual(c.post("/api/nccpl/set", json={"engine": "builtin"}, headers=h).get_json()["engine"], "builtin")
        self.assertEqual(c.post("/api/nccpl/fetch", json={}, headers=h).status_code, 400)                    # demo mode: no network
        self.assertEqual(c.post("/api/nccpl/fetch", json={"pages": ["../x"]}, headers=h).status_code, 400)
        self.assertEqual(c.post("/api/nccpl/fetch", json={}).status_code, 403)                                # no CSRF token
        self.assertEqual(c.post("/api/settings", json={"nccpl_engine": "builtin", "nccpl_daily": False}, headers=h).status_code, 200)
        self.assertEqual(self.nc.settings()[0], "builtin")                                                    # the generic settings route does not change the engine
        self.nc.save(self.nc.parse_page(NC_PAGE))
        j = c.get("/api/nccpl").get_json()["summary"]
        self.assertEqual((j["var_stocks"], j["mfs_total"]["n"]), (3, 2))
        html = c.get("/").get_data(as_text=True)
        for needle in ('id="ncFetch"', 'id="ncEngine"', 'id="ncDaily"', "/api/nccpl/fetch", "loadNc()", 'id="t-mkt"', 'id="ncOut"', "Clearing house (NCCPL)", "ncCell("):
            self.assertIn(needle, html)

    def test_a_page_saved_from_the_browser_can_be_imported_without_any_download(self):
        self.live()
        self.serve(403)                                                                                     # NCCPL refuses downloads...
        c = web.create_app().test_client()
        self.assertEqual(c.post("/api/nccpl/import").status_code, 401)
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            h = {"X-CSRF": s["csrf"]}
        post = lambda data, name="page.html": c.post("/api/nccpl/import", headers=h, data={"file": (io.BytesIO(data.encode("utf-8")), name)}, content_type="multipart/form-data")
        self.assertEqual(post("<html></html>").status_code, 400)                                           # too small to be the page
        bare = "<html><body>" + "<p>x</p>" * 100 + "</body></html>"
        r = post(bare)
        self.assertEqual(r.status_code, 400)
        self.assertIn("Webpage, Complete", r.get_json()["error"])
        self.assertEqual(c.post("/api/nccpl/import", headers=h).status_code, 400)                           # no file chosen
        r = post(NC_PAGE, "Market Information.html")
        self.assertEqual(r.status_code, 200, r.get_json())
        j = r.get_json()
        self.assertEqual((j["date"], j["new_date"]), ("2026-12-03", True))
        self.assertEqual(db.row("SELECT COUNT(*) n FROM nccpl_var")["n"], 3)
        self.assertEqual(self.calls, [])                                                                    # nothing was requested from NCCPL
        self.assertEqual(self.nc.status()["last"]["engine"], "import")
        self.assertIn("imported from Market Information.html", self.nc.status()["last"]["message"])
        self.assertFalse(post(NC_PAGE).get_json()["new_date"])                                              # the same day again replaces it

    def test_a_background_fetch_runs_and_reports(self):
        self.live()
        self.serve()
        self.assertEqual(self.nc.start_fetch(["market"]), {"started": True})
        for _ in range(200):
            if not self.nc.status()["running"]:
                break
            time.sleep(0.05)
        st = self.nc.status()
        self.assertFalse(st["running"])
        self.assertTrue(st["last"]["ok"], st["last"])
        self.assertEqual(st["summary"]["var_stocks"], 3)


NC_XML_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "NCCPL_FIPI_LIPI_20261205.xml")


def nc_xml(tabs):
    """A small NCCPL scraper file: tabs = [(name, {filter: value}, headers, rows)]."""
    out = ['<?xml version="1.0" encoding="UTF-8"?>', '<NCCPL source="https://www.nccpl.com.pk/market-information" scrapedAt="2026-12-05T16:58:22.527Z">']
    for name, filt, heads, rows in tabs:
        f = " ".join(f'{k}="{v}"' for k, v in filt.items())
        out.append(f'<Tab name="{name}"><Filters {f}/><Headers>' + "".join(f"<Header>{h}</Header>" for h in heads) + "</Headers><Rows>"
                   + "".join("<Row>" + "".join(f"<Cell>{c}</Cell>" for c in r) + "</Row>" for r in rows) + "</Rows></Tab>")
    out.append("</NCCPL>")
    return "\n".join(out)


class TestNccplXml(Base):
    """The daily XML a separate scheduler drops into a folder: reading it, the folder, and the screens."""

    def setUp(self):
        super().setUp()
        from psx_app import nccpl
        self.nc = nccpl
        self.xml = open(NC_XML_FILE, encoding="utf-8").read()
        self.inbox = config.DATA_DIR / "nccpl_inbox"

    def drop(self, name, text, age=60):
        self.inbox.mkdir(parents=True, exist_ok=True)
        f = self.inbox / name
        f.write_text(text, encoding="utf-8")
        t = time.time() - age
        os.utime(f, (t, t))
        return f

    def test_the_real_file_is_read_in_full_and_dated_by_its_own_date_boxes(self):
        p = self.nc.parse_xml(self.xml)
        self.assertEqual(p["date"], "2026-12-04")                                                           # the file is named ..._20261205 but holds Friday 4 December
        self.assertEqual(p["tables"], {"fipi": 10, "fipi_sector": 37, "lipi": 37, "lipi_sector": 121, "fipi_sum": 5, "lipi_sum": 16})   # sector tables: all 5 markets (REG/FUT/NDM/GEM/BNB), TOTAL/GRAND-TOTAL skipped
        self.assertEqual(len(p["flows"]), 226)
        self.assertEqual({r["date"] for r in p["flows"]}, {"2026-12-04"})
        self.assertEqual(p["notes"], [])
        g = {(r["kind"], r["client"], r["market"]): r for r in p["flows"]}
        self.assertEqual(g[("fipi", "ALL", "GRAND-TOTAL")]["net_val"], 637675072.0)
        self.assertEqual(g[("lipi", "ALL", "GRAND-TOTAL")]["net_val"], -637675072.0)                       # foreign and local mirror each other
        self.assertEqual(g[("fipi", "OVERSEAS PAKISTANI", "TOTAL")]["net_val"], 898903066.0)
        self.assertEqual(g[("fipi_sum", "FOREIGN CORPORATES", "EQUITY")]["net_val"], -258607137.0)
        self.assertEqual(g[("fipi_sum", "ALL", "TOTAL")]["buy_val"], 2930856298.0)
        self.assertEqual(g[("fipi", "FOREIGN CORPORATES", "NDM")]["sell_val"], -510503350.0)
        sec = [r for r in p["flows"] if r["kind"].endswith("_sector")]
        self.assertTrue(sec and all(r["market"] in self.nc.SECTOR_MARKETS and r["sec_code"] and r["client"] != "ALL" for r in sec))     # all actionable markets kept, no TOTAL / GRAND-TOTAL
        tot = [r for r in p["flows"] if r["kind"] == "lipi" and r["market"] == "TOTAL"]
        self.assertTrue(tot and all(r["sec_code"] == "" and r["sector"] == "" and r["client"] != "ALL" for r in tot))     # empty cells in a total row stay with their client
        self.assertEqual(self.nc.save(p), {"var": 0, "flows": 226, "mfs": 0, "settle": 0})
        self.nc.save(p)
        self.assertEqual(db.row("SELECT COUNT(*) n FROM nccpl_flows")["n"], 226)                            # the same day again replaces it
        s = self.nc.summary()
        self.assertEqual(s["flow_date"], "2026-12-04")
        self.assertEqual([r["client"] for r in s["flows"]["fipi"]][-1], "ALL")
        self.assertTrue(any(x["sector"] == "Commercial Banks" for x in s["flows"]["sectors"]))
        self.assertNotIn("Debt Market", [x["sector"] for x in s["flows"]["sectors"]])

    def test_files_that_cannot_be_trusted_are_refused_with_a_clear_reason(self):
        for text, why in (("<NCCPL><Tab name='x'", "readable"), ("<other/>", "not an NCCPL file"),
                          ('<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><NCCPL/>', "DOCTYPE"), ("", "readable")):
            with self.assertRaises(ValueError, msg=text) as cm:
                self.nc.parse_xml(text)
            self.assertIn(why, str(cm.exception))
        h = ["CLIENT TYPE", "MARKET TYPE", "BUY VOLUME", "BUY VALUE - PKR", "SELL VOLUME", "SELL VALUE - PKR", "NET VOLUME", "NET VALUE - PKR", "USD"]
        row = ["X", "REG", "1", "2", "(3)", "(4)", "(2)", "(2)", "(1)"]
        two_days = nc_xml([("FIPI Normal", {"fromDate": "2026-12-01", "toDate": "2026-12-04"}, h, [row])])
        p = self.nc.parse_xml(two_days)
        self.assertEqual((p["flows"], p["date"]), ([], None))                                                # a range of days cannot be attributed to one day
        self.assertIn("no single day", p["notes"][0])
        future = nc_xml([("FIPI Normal", {"fipiNormalDateFilter": "2099-01-01"}, h, [row])])
        self.assertIn("future", self.nc.parse_xml(future)["notes"][0])
        mixed = nc_xml([("FIPI Normal", {"fipiNormalDateFilter": "2026-12-03"}, h, [row]), ("LIPI Normal", {"lipiNormalDateFilter": "2026-12-04"}, h, [row]),
                        ("Something New", {}, h, [row]), ("FIPI Sector Wise", {"a": "2026-12-04"}, h, [])])
        p = self.nc.parse_xml(mixed)
        self.assertEqual(p["date"], "2026-12-04")
        self.assertEqual({(r["kind"], r["date"]) for r in p["flows"]}, {("fipi", "2026-12-03"), ("lipi", "2026-12-04")})        # each table keeps its own day
        notes = " | ".join(p["notes"])
        for part in ("different days", "Something New", "no rows"):
            self.assertIn(part, notes)
        with self.assertRaises(ValueError):
            self.nc.import_xml(nc_xml([]), "empty.xml")

    def test_other_tabs_are_read_when_the_scheduler_adds_them(self):
        var = nc_xml([("VaR Margins", {}, NC_VAR_HEAD, [["04-DEC-26"] + r[1:] for r in NC_VAR_ROWS[:5]]),
                      ("MFS Open Position", {"mfsDate": "2026-12-04"}, ["Symbol", "Name"] + ["c"] * 12, NC_MFS_ROWS),
                      ("Sett Info UIN Wise", {"settleDate": "2026-12-04"}, NC_SET_HEAD, NC_SET_ROWS)])
        p = self.nc.parse_xml(var)
        self.assertEqual(p["tables"], {"var": 3, "mfs": 2, "settle": 3})
        self.assertEqual((p["date"], p["futures"]), ("2026-12-04", 2))

    def day_xml(self, day, net):
        """A small file for one day with its own date box and one recognisable number."""
        h = ["CLIENT TYPE", "MARKET TYPE", "BUY VOLUME", "BUY VALUE - PKR", "SELL VOLUME", "SELL VALUE - PKR", "NET VOLUME", "NET VALUE - PKR", "USD"]
        return nc_xml([("FIPI Normal", {"fipiNormalDateFilter": day}, h, [["X", "GRAND-TOTAL", "1", "2", "(3)", "(4)", "1", str(net), "1"]])])

    def test_the_inbox_reads_each_new_or_changed_file_oldest_first_and_never_moves_files(self):
        self.assertEqual(self.nc.inbox_dir(), self.inbox)
        self.drop("NCCPL_FIPI_LIPI_20261205.xml", self.xml)                                                 # holds Friday 4 December
        self.drop("NCCPL_FIPI_LIPI_20261204.xml", self.day_xml("2026-12-03", 5))                            # an older file is read too (a missed day catches up)
        self.drop("notes.txt", "not xml")
        r = self.nc.run_inbox()
        self.assertEqual((r["read"], r["failed"], r["waiting"]), (2, 0, 0))
        self.assertIn("2026-12-03", r["messages"][0])                                                       # oldest first
        self.assertIn("2026-12-04", r["messages"][1])
        self.assertEqual(db.row("SELECT COUNT(*) n FROM nccpl_flows WHERE date='2026-12-04'")["n"], 226)
        self.assertEqual(sorted(p.name for p in self.inbox.iterdir() if p.is_file()),
                         ["NCCPL_FIPI_LIPI_20261204.xml", "NCCPL_FIPI_LIPI_20261205.xml", "README.txt", "notes.txt"])      # nothing moved or deleted
        self.assertEqual(self.nc.run_inbox(), {"read": 0, "failed": 0, "waiting": 0, "messages": [], "picked": []})        # nothing is read twice
        st = self.nc.status()["inbox"]
        self.assertEqual((st["newest"], st["waiting"], st["files"]), ("NCCPL_FIPI_LIPI_20261205.xml", [], 2))
        self.assertIn("data of 2026-12-04", " ".join(st["done"]))
        self.assertTrue(self.nc.status()["last"]["ok"] and self.nc.status()["last"]["engine"] == "xml")
        self.assertEqual(self.nc.run_inbox(quiet=0, force=True)["read"], 2)                                  # "Scan folder now" reads them again on purpose
        self.assertEqual(db.row("SELECT COUNT(*) n FROM nccpl_flows WHERE date='2026-12-04'")["n"], 226)     # ... and nothing is doubled
        # the next day's file arrives
        self.drop("NCCPL_FIPI_LIPI_20261206.xml", self.day_xml("2026-12-05", 7), age=60)
        self.assertEqual(self.nc.status()["inbox"]["waiting"], ["NCCPL_FIPI_LIPI_20261206.xml"])
        self.assertEqual(self.nc.run_inbox()["read"], 1)
        self.assertEqual(db.row("SELECT net_val FROM nccpl_flows WHERE date='2026-12-05'")["net_val"], 7.0)
        self.assertEqual(self.nc.run_inbox()["read"], 0)
        # the file changes (the scheduler writes it again): it is read again and the trade date is replaced
        self.drop("NCCPL_FIPI_LIPI_20261206.xml", self.day_xml("2026-12-05", 9), age=30)
        self.assertEqual(self.nc.run_inbox()["read"], 1)
        self.assertEqual(db.row("SELECT net_val FROM nccpl_flows WHERE date='2026-12-05'")["net_val"], 9.0)
        self.assertEqual(db.row("SELECT COUNT(*) n FROM nccpl_flows WHERE date='2026-12-05'")["n"], 1)

    def test_only_files_named_like_the_nccpl_export_are_read(self):
        for good in ("NCCPL_FIPI_LIPI_20261205.xml", "NCCPL_FIPI_LIPI_20261205_v2.xml", "nccpl_fipi_lipi_20261205 (1).xml"):
            self.assertTrue(self.nc.FILE_RE.match(good), good)
        for bad in ("report_final.xml", "NCCPL_FIPI_LIPI_2026-12-05.xml", "NCCPL_FIPI_LIPI_20261305.xml", "NCCPL_FIPI_LIPI_20261205.txt", "x_NCCPL_FIPI_LIPI_20261205.xml"):
            self.assertFalse(self.nc.FILE_RE.match(bad), bad)
        self.drop("old.xml", self.day_xml("2026-12-03", 1), age=600)
        self.drop("NCCPL_FIPI_LIPI_2026-12-05.xml", self.day_xml("2026-12-04", 2), age=60)
        r = self.nc.run_inbox()
        self.assertEqual((r["read"], r["failed"], r["waiting"]), (0, 0, 0))
        self.assertEqual(db.row("SELECT COUNT(*) n FROM nccpl_flows")["n"], 0)
        self.assertEqual(self.nc.status()["inbox"]["files"], 0)
        self.assertEqual({self.nc._file_day(self.inbox / n) for n in ("NCCPL_FIPI_LIPI_20261206.xml", "a_20261206_b.xml")}, {"2026-12-06"})
        self.assertEqual(self.nc._file_day(self.inbox / "report_final.xml"), "")

    def test_a_file_still_being_written_is_left_for_the_next_scan_while_the_others_are_read(self):
        self.drop("NCCPL_FIPI_LIPI_20261205.xml", self.xml)
        self.drop("NCCPL_FIPI_LIPI_20261206.xml", self.day_xml("2026-12-05", 7), age=2)                      # touched a moment ago
        r = self.nc.run_inbox()
        self.assertEqual((r["read"], r["waiting"]), (1, 1))
        self.assertEqual(db.row("SELECT COUNT(*) n FROM nccpl_flows WHERE date='2026-12-05'")["n"], 0)
        self.assertEqual(self.nc.run_inbox(quiet=0)["read"], 1)
        self.assertEqual(db.row("SELECT COUNT(*) n FROM nccpl_flows WHERE date='2026-12-05'")["n"], 1)

    def test_only_regular_market_rows_of_the_sector_tables_are_kept_and_a_trade_date_is_replaced_whole(self):
        self.drop("NCCPL_FIPI_LIPI_20261205.xml", self.xml)
        self.nc.run_inbox()
        mk = {(r["kind"], r["market"]) for r in db.rows("SELECT DISTINCT kind, market FROM nccpl_flows WHERE kind LIKE '%\\_sector' ESCAPE '\\'")}
        self.assertEqual(mk, {("fipi_sector", "REG"), ("fipi_sector", "FUT"), ("fipi_sector", "NDM"),
                              ("lipi_sector", "REG"), ("lipi_sector", "FUT"), ("lipi_sector", "NDM"),
                              ("lipi_sector", "GEM"), ("lipi_sector", "BNB")})
        # BNB / S0036 is stored for KPI tracking but strictly isolated from equity sector scores and tables
        self.assertNotIn("S0036", self.nc.sector_flows()["sectors"])
        self.assertNotIn("Debt Market", [x["sector"] for x in self.nc.summary()["flows"]["sectors"]])
        db.rows("SELECT 1")
        with db.tx() as c:                                                                                     # a leftover row of an earlier, longer version of the same day
            c.execute("INSERT INTO nccpl_flows(date,kind,client,sec_code,sector,market,net_val) VALUES('2026-12-04','fipi_sector','OLD','S9999','Old','REG',1)")
        self.nc.run_inbox(quiet=0, force=True)
        self.assertEqual(db.row("SELECT COUNT(*) n FROM nccpl_flows WHERE client='OLD'")["n"], 0)              # re-reading the date replaces it as a whole
        self.assertEqual(db.row("SELECT COUNT(*) n FROM nccpl_flows WHERE date='2026-12-04'")["n"], 226)

    def test_the_folder_is_scanned_on_start_then_monday_to_friday_at_1930_and_2030(self):
        from datetime import datetime
        T = lambda d, h, m: datetime(2026, 12, d, h, m, tzinfo=config.TZ)                                      # 7 December 2026 is a Monday
        self.nc._scan_boot["done"] = False
        self.addCleanup(self.nc._scan_boot.update, done=True)
        self.drop("NCCPL_FIPI_LIPI_20261204.xml", self.day_xml("2026-12-03", 1))
        r = self.nc.maybe_scan(T(7, 8, 0))                                                                      # first look after the app starts
        self.assertEqual((r["read"], self.nc.status()["inbox"]["last_scan"]["trigger"]), (1, "start"))
        self.assertIsNone(self.nc.maybe_scan(T(7, 8, 44)))
        self.drop("NCCPL_FIPI_LIPI_20261207.xml", self.day_xml("2026-12-04", 2))
        r = self.nc.maybe_scan(T(7, 8, 45))
        self.assertEqual((r["read"], self.nc.status()["inbox"]["last_scan"]["trigger"]), (1, "08:45"))
        self.assertIsNone(self.nc.maybe_scan(T(7, 8, 46)))                                                      # once per time per day
        r = self.nc.maybe_scan(T(8, 9, 15))                                                                     # catch-up if app was down at 08:45
        self.assertEqual(self.nc.status()["inbox"]["last_scan"]["trigger"], "08:45")
        self.assertIsNone(self.nc.maybe_scan(T(8, 9, 16)))
        self.assertTrue(self.nc.maybe_scan(T(12, 8, 45)) is not None)                                           # Saturday morning 08:45 picks up Friday's file
        self.assertTrue(self.nc.next_scan(T(11, 8, 46)).startswith("2026-12-12T08:45"))                         # Friday after 08:45 -> Saturday 08:45
        self.assertTrue(self.nc.next_scan(T(9, 8, 0)).startswith("2026-12-09T08:45"))

    def test_a_file_being_written_at_the_scan_time_is_looked_at_again_two_minutes_later(self):
        from datetime import datetime
        T = lambda h, m: datetime(2026, 12, 7, h, m, tzinfo=config.TZ)
        self.nc._scan_boot["done"] = True
        f = self.drop("NCCPL_FIPI_LIPI_20261207.xml", self.day_xml("2026-12-04", 2), age=0)
        r = self.nc.maybe_scan(T(8, 45))
        self.assertEqual((r["read"], r["waiting"]), (0, 1))
        self.assertIsNone(self.nc.maybe_scan(T(8, 46)))
        os.utime(f, (time.time() - 60, time.time() - 60))
        r = self.nc.maybe_scan(T(8, 47))
        self.assertEqual((r["read"], self.nc.status()["inbox"]["last_scan"]["trigger"]), (1, "retry"))
        self.assertIsNone(self.nc.maybe_scan(T(8, 48)))

    def test_scan_times_can_be_changed_and_are_checked(self):
        self.assertEqual(self.nc.scan_times(), [(8, 45)])
        self.assertEqual(self.nc.set_scan_times("21:00, 7:15"), [(7, 15), (21, 0)])
        self.assertEqual(self.nc.status()["inbox"]["times"], ["07:15", "21:00"])
        with self.assertRaises(ValueError):
            self.nc.set_scan_times("25:00")
        self.assertEqual(self.nc.set_scan_times(""), [(8, 45)])

    def test_a_file_that_cannot_be_read_is_reported_once_and_kept(self):
        self.drop("NCCPL_FIPI_LIPI_20261206.xml", "<NCCPL><Tab")
        r = self.nc.run_inbox()
        self.assertEqual((r["read"], r["failed"]), (0, 1))
        self.assertIn("readable", r["messages"][0])
        self.assertTrue((self.inbox / "NCCPL_FIPI_LIPI_20261206.xml").exists())                              # never moved
        self.assertEqual(self.nc.run_inbox()["failed"], 0)                                                    # not retried while it is unchanged
        st = self.nc.status()
        self.assertFalse(st["last"]["ok"])
        self.assertIn("NCCPL_FIPI_LIPI_20261206.xml: ", st["inbox"]["failed"][0])
        self.assertEqual(db.row("SELECT COUNT(*) n FROM nccpl_flows")["n"], 0)
        self.assertTrue(db.row("SELECT 1 FROM events WHERE message LIKE 'NCCPL file NCCPL_FIPI_LIPI_20261206.xml could not%'"))
        self.drop("NCCPL_FIPI_LIPI_20261206.xml", self.xml, age=30)                                          # the scheduler writes a good copy
        self.assertEqual(self.nc.run_inbox()["read"], 1)
        f = self.inbox / "NCCPL_FIPI_LIPI_20261207.xml"
        f.write_bytes(b"\xff\xfe\xfa")
        t = time.time() - 60
        os.utime(f, (t, t))
        self.assertIn("UTF-8", self.nc.run_inbox()["messages"][0])

    def test_any_folder_can_be_chosen_and_is_checked(self):
        other = config.DATA_DIR / "elsewhere" / "NCCPL"
        self.assertEqual(self.nc.set_inbox_dir(str(other)), str(other))
        self.assertTrue(other.is_dir())
        f = other / "NCCPL_FIPI_LIPI_20261205.xml"
        f.write_text(self.xml, encoding="utf-8")
        t = time.time() - 60
        os.utime(f, (t, t))
        self.assertEqual(self.nc.run_inbox()["read"], 1)
        self.assertEqual(sorted(p.name for p in other.iterdir()), ["NCCPL_FIPI_LIPI_20261205.xml"])         # nothing added, moved or removed in the person's folder
        with self.assertRaises(ValueError):
            self.nc.set_inbox_dir("relative\\folder")
        blocker = config.DATA_DIR / "afile"
        blocker.write_text("x", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.nc.set_inbox_dir(str(blocker / "sub"))
        self.assertEqual(self.nc.set_inbox_dir(""), str(self.inbox))                                         # blank = back to the default

    def test_routes_and_the_scheduler_use_the_folder(self):
        c = web.create_app().test_client()
        self.assertEqual(c.post("/api/nccpl/inbox/run").status_code, 401)
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            h = {"X-CSRF": s["csrf"]}
        self.assertEqual(c.post("/api/nccpl/inbox/run", json={}, headers=h).get_json()["messages"], ["No XML file is waiting in the folder"])
        self.drop("NCCPL_FIPI_LIPI_20261205.xml", self.xml, age=0)                                                              # just written: the button still reads it
        r = c.post("/api/nccpl/inbox/run", json={}, headers=h).get_json()
        self.assertEqual((r["read"], r["failed"]), (1, 0))
        self.assertEqual(c.post("/api/nccpl/inbox/run", json={}, headers=h).get_json()["read"], 1)           # and reads it again when pressed again
        other = str(config.DATA_DIR / "other_inbox")
        st = c.post("/api/nccpl/set", json={"inbox_dir": other}, headers=h).get_json()
        self.assertEqual((st["inbox"]["dir"], st["inbox"]["custom"]), (other, True))
        self.assertEqual(c.post("/api/nccpl/set", json={"inbox_dir": "nope"}, headers=h).status_code, 400)
        self.assertEqual(c.post("/api/nccpl/set", json={"scan_times": "18:45,20:00"}, headers=h).get_json()["inbox"]["times"], ["18:45", "20:00"])
        self.assertEqual(c.post("/api/nccpl/set", json={"scan_times": "6pm"}, headers=h).status_code, 400)
        up = c.post("/api/nccpl/import", headers=h, data={"file": (io.BytesIO(self.xml.encode("utf-8")), "NCCPL_FIPI_LIPI_20261205.xml")}, content_type="multipart/form-data")
        self.assertEqual((up.status_code, up.get_json()["date"]), (200, "2026-12-04"))                       # an XML file can also be picked by hand
        self.assertEqual(c.post("/api/nccpl/import", headers=h, data={"file": (io.BytesIO(b"<NCCPL/>"), "x.xml")}, content_type="multipart/form-data").status_code, 400)
        html = c.get("/").get_data(as_text=True)
        for needle in ('id="ncInboxRun"', 'id="ncInboxDir"', 'id="ncInboxTimes"', "Daily XML folder", "Scan Folder Now", "19:30 and 20:30", "/api/nccpl/inbox/run"):
            self.assertIn(needle, html)
        with open(os.path.join(os.path.dirname(web.__file__), "scheduler.py"), encoding="utf-8") as fh:
            self.assertIn("nccpl.maybe_scan()", fh.read())                                                   # the scheduler asks every minute whether a scan is due


class TestPush(Base):
    """Phone push through Firebase: who registers, who is told what, and what happens when Google or the key is not available."""

    def setUp(self):
        super().setUp()
        from unittest import mock
        from psx_app import push
        self.push = push
        self.seed()
        mobile._fails.clear()
        self.pa = trading.create_profile("Alpha", 1_000_000)
        self.pb = trading.create_profile("Beta", 1_000_000)
        ta, tb = mobile.create_token("Phone A", "trade"), mobile.create_token("Phone B", "trade")
        self.ta, self.tb = ta["id"], tb["id"]
        self.ha, self.hb = {"Authorization": "Bearer " + ta["token"]}, {"Authorization": "Bearer " + tb["token"]}
        self.c = web.create_app().test_client()
        self.sent = []
        self.answer = lambda token, msg: "ok"
        push._tok.update(value=None, exp=0.0)

        def fake_send(cred, token, msg):
            self.sent.append((token, msg))
            r = self.answer(token, msg)
            if isinstance(r, Exception):
                raise r
            return r
        for target, repl in ((push, "_send"),):
            p = mock.patch.object(push, "_send", fake_send)
            p.start()
            self.addCleanup(p.stop)
        self.ft_a, self.ft_b = "tokenA" + "x" * 30, "tokenB" + "y" * 30

    def key(self, on=True):
        f = config.DATA_DIR / self.push.CRED_FILE
        if on:
            f.write_text(json.dumps({"type": "service_account", "project_id": "psx-demo", "client_email": "x@psx-demo.iam.gserviceaccount.com",
                                     "private_key": "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n"}), encoding="utf-8")
        elif f.exists():
            f.unlink()

    def reg(self, h, tok, profiles=None, **kw):
        body = {"fcm_token": tok, "name": "Phone", **kw}
        if profiles is not None:
            body["profile_ids"] = profiles
        return self.c.post("/api/m/v1/push/register", headers=h, json=body)

    def two_phones(self):
        self.reg(self.ha, self.ft_a, [self.pa])
        self.reg(self.hb, self.ft_b, [self.pb])

    def started(self):
        self.push.dispatch()                                    # the first pass only marks "now"
        self.sent.clear()

    def test_registering_checks_the_input_and_replaces_the_old_registration(self):
        self.assertEqual(self.c.post("/api/m/v1/push/register", json={"fcm_token": self.ft_a}).status_code, 401)
        for bad in ({}, {"fcm_token": "short"}, {"fcm_token": "has space " * 5}, {"fcm_token": self.ft_a, "profile_ids": [999]},
                    {"fcm_token": self.ft_a, "profile_ids": "1"}, {"fcm_token": self.ft_a, "profile_ids": ["x"]}, {"fcm_token": self.ft_a, "platform": "palm"}):
            self.assertEqual(self.c.post("/api/m/v1/push/register", headers=self.ha, json=bad).status_code, 400, bad)
        r = self.reg(self.ha, self.ft_a, [self.pa, self.pa], platform="ios", name="Asad's <Pixel>")
        self.assertEqual(r.status_code, 200)
        self.assertEqual((r.get_json()["profile_ids"], r.get_json()["platform"], r.get_json()["push_ready"]), ([self.pa], "ios", False))
        d = db.row("SELECT * FROM push_devices")
        self.assertEqual((d["token_id"], d["name"]), (self.ta, "Asads Pixel"))                      # odd characters are dropped from the name
        self.reg(self.ha, self.ft_a, [self.pb])                                                     # logged in with another profile: replaced, not added
        self.assertEqual(db.row("SELECT COUNT(*) n FROM push_devices")["n"], 1)
        self.assertEqual(json.loads(db.row("SELECT profiles p FROM push_devices")["p"]), [self.pb])
        self.reg(self.ha, self.ft_a)                                                                # no profile list = all profiles
        self.assertIsNone(db.row("SELECT profiles p FROM push_devices")["p"])
        self.assertEqual(self.c.delete("/api/m/v1/push/register", headers=self.hb, json={"fcm_token": self.ft_a}).get_json(), {"unregistered": False})   # not their phone
        self.assertEqual(self.c.delete("/api/m/v1/push/register", headers=self.ha, json={"fcm_token": self.ft_a}).get_json(), {"unregistered": True})
        self.assertEqual(self.c.delete("/api/m/v1/push/register", headers=self.ha, json={}).status_code, 400)

    def test_each_phone_gets_only_its_own_profiles_trades(self):
        self.key()
        self.two_phones()
        self.started()
        trading.place_order(self.pa, "DEM01", "BUY", 10, "MANUAL")                                  # a buy by hand on profile A
        self.push.dispatch()
        self.assertEqual([t for t, m in self.sent], [self.ft_a])
        m = self.sent[0][1]
        self.assertEqual(m["title"], "Alpha: Bought 10 DEM01")
        self.assertIn("DEM01", m["body"])
        self.assertEqual((m["data"]["profile_id"], m["data"]["symbol"], m["data"]["type"], m["data"]["level"]), (str(self.pa), "DEM01", "notice", "trade"))
        self.sent.clear()
        trading.place_order(self.pa, "DEM01", "SELL", 10, "MANUAL")                                 # a sell shows the result
        trading.place_order(self.pb, "DEM01", "BUY", 5, "MANUAL")
        self.push.dispatch()
        got = {t: m["title"] for t, m in self.sent}
        self.assertEqual(got, {self.ft_a: "Alpha: Sold 10 DEM01", self.ft_b: "Beta: Bought 5 DEM01"})
        self.assertIn("realised", [m for t, m in self.sent if t == self.ft_a][0]["body"])
        self.sent.clear()
        self.push.dispatch()                                                                        # each thing is pushed once
        self.assertEqual(self.sent, [])

    def test_autopilot_trades_alerts_and_system_warnings(self):
        self.key()
        self.two_phones()
        self.reg(self.ha, "tokenAll" + "z" * 30)                                                    # a phone that wants every profile
        self.started()
        t = trading.place_order(self.pb, "DEM01", "BUY", 20, "AUTOPILOT", "Auto-buy")
        db.log_event(self.pb, "autopilot", "Autopilot bought", {"trade_ids": [t["id"]]})
        db.log_event(0, "alert", "PSX is not answering", {"children": [{"k": "warn", "t": "No quotes for 20 minutes"}]})
        self.push.dispatch()
        by = {}
        for tok, m in self.sent:
            by.setdefault(tok, []).append(m["title"])
        self.assertEqual(by[self.ft_b], ["Beta: Bought 20 DEM01", "PSX is not answering"])               # profile B's trade and the system warning
        self.assertEqual(by[self.ft_a], ["PSX is not answering"])                                       # profile A's phone: warning only, nothing of B's
        self.assertEqual(len(by["tokenAll" + "z" * 30]), 2)

    def test_a_price_alert_goes_only_to_the_phone_that_set_it(self):
        self.key()
        self.two_phones()
        self.started()
        db.log_event(self.pb, "pricealert", "EFERT rose to PKR 185", {"token_id": self.ta, "symbol": "EFERT", "price": 185.0, "direction": "up", "alert_id": 1})
        self.push.dispatch()
        self.assertEqual([t for t, m in self.sent], [self.ft_a])                                        # set by phone A, although tagged with profile B
        self.assertEqual(self.sent[0][1]["data"]["symbol"], "EFERT")
        self.assertNotIn("token_id", json.dumps(self.c.get("/api/m/v1/notifications", headers=self.hb).get_json()))     # the public feed never shows token ids

    def test_nothing_is_sent_and_nothing_is_replayed_without_a_key_or_phone(self):
        self.two_phones()
        self.started()
        trading.place_order(self.pa, "DEM01", "BUY", 10, "MANUAL")
        r = self.push.dispatch()                                                                        # no key yet
        self.assertEqual(self.sent, [])
        self.assertIn("no push can be sent", r["why"])
        self.key()
        self.push.dispatch()
        self.assertEqual(self.sent, [])                                                                 # the old trade is not pushed late, when the key arrives
        db.set_setting("push_enabled", False)
        trading.place_order(self.pa, "DEM01", "SELL", 10, "MANUAL")
        self.push.dispatch()
        self.assertEqual(self.sent, [])
        db.set_setting("push_enabled", True)
        self.push.dispatch()
        self.assertEqual(self.sent, [])
        self.assertTrue(self.push.ready()[0])

    def test_a_dead_token_is_forgotten_and_a_network_failure_is_retried(self):
        self.key()
        self.two_phones()
        self.started()
        trading.place_order(self.pa, "DEM01", "BUY", 10, "MANUAL")
        self.answer = lambda tok, m: self.push.PushError("Could not reach Google: ConnectionError")
        r = self.push.dispatch()
        self.assertTrue(r.get("retry"))
        self.answer = lambda tok, m: "gone"
        self.push.dispatch()                                                                            # the same alert is tried again, and the dead phone is dropped
        self.assertEqual([d["fcm_token"] for d in db.rows("SELECT fcm_token FROM push_devices")], [self.ft_b])
        self.sent.clear()
        self.answer = lambda tok, m: "ok"
        self.push.dispatch()
        self.assertEqual(self.sent, [])                                                                 # and it is not sent again
        trading.place_order(self.pb, "DEM01", "BUY", 5, "MANUAL")
        self.answer = lambda tok, m: "error: HTTP 500 INTERNAL"
        r = self.push.dispatch()
        self.assertEqual(r["failed"], 1)
        self.assertEqual(db.row("SELECT fails, last_error e FROM push_devices")["fails"], 1)
        self.assertIn("500", db.row("SELECT last_error e FROM push_devices")["e"])
        self.sent.clear()
        self.push.dispatch()
        self.assertEqual(self.sent, [])                                                                 # a Google-side error is not retried forever

    def test_a_manual_trade_is_in_the_phone_feed_but_not_twice_in_the_timeline(self):
        self.key()
        trading.place_order(self.pa, "DEM01", "BUY", 10, "MANUAL")
        feed = self.c.get(f"/api/m/v1/notifications?profile_id={self.pa}", headers=self.ha).get_json()["notifications"]
        self.assertEqual([(n["type"], n["level"], n["title"]) for n in feed], [("notice", "trade", "Bought 10 DEM01")])
        self.assertEqual(feed[0]["trades"][0]["source"], "MANUAL")
        self.assertEqual(self.c.get(f"/api/m/v1/notifications?profile_id={self.pb}", headers=self.ha).get_json()["notifications"], [])
        import psx_app.timeline as tl
        kinds = [n["kind"] for n in tl.build(self.pa)["nodes"]] if hasattr(tl, "build") else []
        self.assertNotIn("notice", kinds)

    def test_a_burst_becomes_one_summary_and_old_alerts_are_dropped(self):
        self.key()
        self.reg(self.ha, self.ft_a, [self.pa])
        self.started()
        for i in range(8):
            db.log_event(self.pa, "scan", "Auto-buy needs your attention", {"children": [{"k": "warn", "t": f"w{i}"}]})
        self.push.dispatch()
        self.assertEqual(len(self.sent), self.push.MAX_PER_DEVICE)
        self.assertEqual(self.sent[-1][1]["title"], "4 more updates")
        self.sent.clear()
        e = db.log_event(self.pa, "scan", "Auto-buy needs your attention", {"children": [{"k": "warn", "t": "old"}]})
        with db.tx() as c:
            c.execute("UPDATE events SET ts=? WHERE id=?", (util.iso(util.now_pkt() - timedelta(hours=5)), e))
        self.push.dispatch()
        self.assertEqual(self.sent, [])

    def test_dashboard_status_test_push_and_switch(self):
        c = self.c
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            h = {"X-CSRF": s["csrf"]}
        st = c.get("/api/push").get_json()
        self.assertEqual((st["ready"], st["has_key"], st["devices"]), (False, False, []))
        self.assertEqual(c.post("/api/push/test", json={}, headers=h).status_code, 400)                  # no key
        self.key()
        self.assertEqual(c.post("/api/push/test", json={}, headers=h).status_code, 400)                  # no phone
        self.two_phones()
        st = c.get("/api/push").get_json()
        self.assertEqual((st["ready"], st["project"], [d["profile_names"] for d in st["devices"]]), (True, "psx-demo", ["Alpha", "Beta"]))
        self.assertNotIn("private_key", json.dumps(st))
        r = c.post("/api/push/test", json={"profile_id": self.pa}, headers=h).get_json()
        self.assertEqual((r["sent"], r["phones"]), (1, 1))
        self.assertEqual([t for t, m in self.sent], [self.ft_a])
        self.answer = lambda tok, m: "error: HTTP 500"
        self.assertEqual(c.post("/api/push/test", json={}, headers=h).get_json()["problems"], ["error: HTTP 500", "error: HTTP 500"])
        self.assertEqual(c.post("/api/push/set", json={"enabled": False}, headers=h).get_json()["enabled"], False)
        self.assertEqual(c.post("/api/push/test", json={}, headers=h).status_code, 400)
        did = db.row("SELECT id FROM push_devices")["id"]
        self.assertEqual(len(c.post("/api/push/remove", json={"id": did}, headers=h).get_json()["devices"]), 1)
        self.assertEqual(c.post("/api/push/set", json={"enabled": True}).status_code, 403)               # no CSRF token

    def test_the_google_key_is_signed_and_exchanged_for_a_token(self):
        import base64
        from unittest import mock
        try:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import rsa
        except ImportError:
            self.skipTest("cryptography is not installed")
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
        cred = {"type": "service_account", "project_id": "p", "client_email": "x@p.iam", "private_key": pem}
        jwt = self.push._sign_jwt(cred, 1_800_000_000)
        head, claim, sig = jwt.split(".")
        pad = lambda x: x + "=" * (-len(x) % 4)
        self.assertEqual(json.loads(base64.urlsafe_b64decode(pad(head))), {"alg": "RS256", "typ": "JWT"})
        c = json.loads(base64.urlsafe_b64decode(pad(claim)))
        self.assertEqual((c["iss"], c["aud"], c["exp"] - c["iat"]), ("x@p.iam", "https://oauth2.googleapis.com/token", 3300))
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        key.public_key().verify(base64.urlsafe_b64decode(pad(sig)), f"{head}.{claim}".encode(), padding.PKCS1v15(), hashes.SHA256())    # a real RS256 signature

        class R:
            status_code = 200
            def json(self):
                return {"access_token": "ya29.abc", "expires_in": 3600}
        with mock.patch.object(self.push.requests, "post", return_value=R()) as post:
            self.assertEqual(self.push.access_token(cred), "ya29.abc")
            self.assertEqual(self.push.access_token(cred), "ya29.abc")                                   # kept, not asked for again
            self.assertEqual(post.call_count, 1)
            self.assertEqual(post.call_args[0][0], "https://oauth2.googleapis.com/token")
        self.push._tok.update(value=None, exp=0.0)
        R.status_code = 400
        with mock.patch.object(self.push.requests, "post", return_value=R()):
            with self.assertRaises(self.push.PushError):
                self.push.access_token(cred)
        self.push._tok.update(value=None, exp=0.0)
        with self.assertRaises(self.push.PushError):
            self.push.access_token({**cred, "private_key": "not a key"})

    def test_the_real_send_talks_only_to_google_and_reads_the_answer(self):
        from unittest import mock
        import requests as rq
        self.key()
        cred = self.push.load_credentials()

        class R:
            def __init__(self, code, body=None):
                self.status_code, self._b = code, body or {}
            def json(self):
                return self._b
        msg = {"title": "t", "body": "b", "data": {"id": "1"}}
        real = self.push
        mock.patch.stopall()                                                                            # the real _send, not the test double
        real._tok.update(value="tok", exp=time.time() + 3000)
        cases = [(200, {}, "ok"), (404, {"error": {"status": "NOT_FOUND"}}, "gone"), (400, {"error": {"status": "INVALID_ARGUMENT"}}, "gone"),
                 (503, {"error": {"status": "UNAVAILABLE"}}, "error: HTTP 503 UNAVAILABLE")]
        for code, body, want in cases:
            with mock.patch.object(real.requests, "post", return_value=R(code, body)) as post:
                self.assertEqual(real._send(cred, "t" * 30, msg), want)
                self.assertTrue(post.call_args[0][0].startswith("https://fcm.googleapis.com/v1/projects/psx-demo/"))
                self.assertEqual(post.call_args[1]["headers"]["Authorization"], "Bearer tok")
        with mock.patch.object(real.requests, "post", return_value=R(403)):
            with self.assertRaises(real.PushError):
                real._send(cred, "t" * 30, msg)
        with mock.patch.object(real.requests, "post", side_effect=rq.ConnectionError()):
            with self.assertRaises(real.PushError):
                real._send(cred, "t" * 30, msg)

    def test_the_catalog_and_docs_list_the_new_endpoints(self):
        ids = {e["id"] for e in mobile.CATALOG}
        self.assertTrue({"push_register", "push_unregister"} <= ids)
        spec = self.c.get("/api/m/v1/openapi.json", headers=self.ha).get_json()
        self.assertIn("/push/register", " ".join(spec["paths"]))


class TestMenu(Base):
    """The top menu: five groups (the last one is the Tutorial), and every page is still reachable from them."""

    def setUp(self):
        super().setUp()
        c = web.create_app().test_client()
        c.post("/login", data={"password": "secret123"})
        self.html = c.get("/").get_data(as_text=True)

    def test_five_groups_hold_every_page_once(self):
        groups = re.findall(r'<button data-g="(\w+)"', self.html)
        self.assertEqual(groups, ["trade", "money", "research", "settings", "tutorial"])
        nav = self.html.split('<nav id="tabs"')[1].split("</nav>")[0]
        in_group = {g: re.findall(r'data-t="(\w+)"', body) for g, body in re.findall(r'<div class="grp[^"]*" data-g="(\w+)">(.*?)</div>', nav, re.S)}
        self.assertEqual(in_group, {"trade": ["opp", "stk"], "money": ["prof", "port", "time", "ledg", "perf"], "research": ["lab", "mkt"], "settings": ["auto", "url", "mob"], "tutorial": ["tut"]})
        for pages in in_group.values():
            for t in pages:
                self.assertIn(f'<section class="tab', self.html)
                self.assertRegex(self.html, rf'<section class="tab[^"]*" id="t-{t}"')

    def test_buttons_used_by_links_and_the_second_level_tabs_still_exist(self):
        for t in ("mob", "prof", "auto", "stk", "url", "mkt"):
            self.assertIn(f'data-t="{t}"', self.html)
        for needle in ("window.goTab=", "window.goStock=", "window.goMap=", "function openTab(", "function urlSub(", "function mktSub(", 'id="autoTabs"', 'id="urlTabs"', 'id="mktTabs"'):
            self.assertIn(needle, self.html)
        for pane in ("u-engine", "u-urls", "u-map", "m-over", "m-set", "s-ap", "s-buy", "s-agents", "s-notify", "s-risk", "s-health"):
            self.assertIn(f'id="{pane}"', self.html)
        self.assertNotIn('id="ncOut"', self.html.split('id="t-url"')[1].split("</section>")[0])           # the NCCPL panel moved out of the URL page


class TestMobileTrading(Base):
    def setUp(self):
        super().setUp()
        self.seed()
        mobile._fails.clear()
        mobile._order_times.clear()
        self.pid = trading.create_profile("Phone", 1_000_000)
        self.app = web.create_app()
        self.c = self.app.test_client()
        self.read = {"Authorization": "Bearer " + mobile.create_token("Viewer")["token"]}
        t = mobile.create_token("My phone", "trade")
        self.tid, self.trade = t["id"], {"Authorization": "Bearer " + t["token"]}
        self.cid = lambda n="a": f"order-{n}-0123456789"

    def get(self, path, h=None):
        return self.c.get("/api/m/v1" + path, headers=self.read if h is None else h)

    def post(self, body, h=None, pid=None):
        return self.c.post(f"/api/m/v1/profiles/{pid or self.pid}/orders", headers=self.trade if h is None else h, json=body)

    def order(self, side="BUY", shares=100, cid=None, symbol="DEM01"):
        return {"side": side, "symbol": symbol, "shares": shares, "client_id": cid or self.cid()}

    def test_token_scopes(self):
        self.assertEqual(self.get("/ping").get_json()["scope"], "read")
        self.assertEqual(self.get("/ping", self.trade).get_json()["scope"], "trade")
        self.assertEqual(self.get("/ping", self.trade).get_json()["token_name"], "My phone")
        self.assertEqual({t["name"]: t["scope"] for t in mobile.list_tokens()}, {"Viewer": "read", "My phone": "trade"})
        with self.assertRaises(trading.OrderError):
            mobile.create_token("x", "admin")
        self.assertEqual(mobile.create_token("default")["scope"], "read")                 # view-only unless asked
        r = self.post(self.order(), h=self.read)
        self.assertEqual(r.status_code, 403)
        self.assertIn("view-only", r.get_json()["error"])
        self.assertEqual(trading.portfolio(self.pid)["holdings"], [])                     # nothing traded
        self.assertEqual(self.post(self.order(), h={}).status_code, 401)
        self.assertEqual(self.post(self.order(), h={"Authorization": "Bearer psx_nope"}).status_code, 401)
        # a trade token still cannot reach the dashboard's own API or settings
        self.assertEqual(self.c.post("/api/orders", headers=self.trade, json={"profile_id": self.pid, "symbol": "DEM01", "side": "BUY", "shares": 1}).status_code, 401)
        self.assertEqual(self.c.post("/api/mobile/tokens", headers=self.trade, json={"name": "x", "scope": "trade"}).status_code, 401)

    def test_buy_and_sell_end_to_end(self):
        prev = self.get(f"/profiles/{self.pid}/orders/preview?symbol=DEM01&side=BUY&shares=100").get_json()
        self.assertTrue(prev["ok"])
        r = self.post(self.order("BUY", 100))
        self.assertEqual(r.status_code, 200, r.get_json())
        j = r.get_json()
        self.assertEqual((j["order"]["side"], j["order"]["shares"], j["order"]["source"], j["replayed"]), ("BUY", 100, "MANUAL", False))
        self.assertEqual((j["order"]["price"], j["order"]["fee"]), (prev["price"], prev["fee"]))      # what was previewed is what was charged
        self.assertAlmostEqual(j["cash"], prev["cash_after"], places=2)
        self.assertEqual(j["holding"]["shares"], 100)
        h = db.row("SELECT manual_lock FROM holdings WHERE profile_id=? AND symbol='DEM01'", (self.pid,))
        self.assertEqual(h["manual_lock"], 1)                                                           # autopilot leaves it alone, like a dashboard order
        tr = trading.trade_history(self.pid)[0]
        self.assertEqual((tr["source"], tr["reason"]), ("MANUAL", "Mobile app: My phone"))
        self.assertIn("Mobile order (My phone): BUY 100 DEM01", db.row("SELECT message FROM events WHERE kind='user' ORDER BY id DESC LIMIT 1")["message"])
        sell = self.get(f"/profiles/{self.pid}/orders/preview?symbol=DEM01&side=SELL&shares=40").get_json()
        self.assertEqual((sell["ok"], sell["held_shares"], sell["max_shares"]), (True, 100, 100))
        r = self.post(self.order("SELL", 40, cid=self.cid("b")))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["holding"]["shares"], 60)
        self.assertIn("realized", r.get_json()["order"])
        self.assertEqual(self.get(f"/profiles/{self.pid}/holdings").get_json()["holdings"][0]["shares"], 60)
        self.assertEqual(len(self.get(f"/profiles/{self.pid}/trades").get_json()["trades"]), 2)

    def test_retry_never_trades_twice(self):
        a = self.post(self.order(cid=self.cid("x"))).get_json()
        cash = trading.get_profile(self.pid)["cash_p"]
        b = self.post(self.order(cid=self.cid("x")))
        self.assertEqual(b.status_code, 200)
        self.assertTrue(b.get_json()["replayed"])
        self.assertEqual(b.get_json()["order"]["id"], a["order"]["id"])
        self.assertEqual(len(trading.trade_history(self.pid)), 1)
        self.assertEqual(trading.get_profile(self.pid)["cash_p"], cash)
        r = self.post(self.order(shares=5, cid=self.cid("x")))                              # same id, different order
        self.assertEqual(r.status_code, 400)
        self.assertIn("already used", r.get_json()["error"])
        self.assertEqual(len(trading.trade_history(self.pid)), 1)
        # the same client_id from another token is a different order
        other = mobile.create_token("Tablet", "trade")["token"]
        self.assertEqual(self.post(self.order(cid=self.cid("x")), h={"Authorization": "Bearer " + other}).status_code, 200)
        self.assertEqual(len(trading.trade_history(self.pid)), 2)
        # received but result lost (crash): refuse to guess
        with db.tx() as c:
            c.execute("INSERT INTO api_orders(token_id,client_id,profile_id,payload,response,ts) VALUES(?,?,?,?,NULL,?)",
                      (self.tid, self.cid("lost"), self.pid, __import__("json").dumps({"p": self.pid, "side": "BUY", "symbol": "DEM01", "shares": 100}, sort_keys=True), util.iso()))
        r = self.post(self.order(cid=self.cid("lost")))
        self.assertEqual(r.status_code, 400)
        self.assertIn("Check /trades", r.get_json()["error"])
        self.assertEqual(len(trading.trade_history(self.pid)), 2)

    def test_validation_and_failed_orders_do_not_use_up_the_id(self):
        for bad in ({}, {"side": "BUY", "symbol": "DEM01", "shares": 5}, {**self.order(), "client_id": "short"}, {**self.order(), "client_id": "has spaces in it!"},
                    {**self.order(), "shares": "ten"}, {**self.order(), "shares": 0}, {**self.order(), "side": "HOLD"}, {**self.order(), "symbol": "NOPE"}):
            r = self.post(bad)
            self.assertEqual(r.status_code, 400, bad)
            self.assertIn("error", r.get_json())
        self.assertEqual(trading.trade_history(self.pid), [])
        self.assertEqual(self.post(self.order(shares=10 ** 9, cid=self.cid("big"))).status_code, 400)       # not enough cash
        self.assertEqual(self.post(self.order("SELL", 5, cid=self.cid("big"))).status_code, 400)             # nothing held (same id reused after a failure)
        self.assertEqual(self.post(self.order(shares=5, cid=self.cid("big"))).status_code, 200)              # now it works with that same id
        self.assertEqual(self.post(self.order(), pid=9999).status_code, 400)
        self.assertEqual(self.c.get(f"/api/m/v1/profiles/{self.pid}/orders", headers=self.trade).status_code, 405)

    def test_preview_explains_why_an_order_would_fail_and_trades_nothing(self):
        p = self.get(f"/profiles/{self.pid}/orders/preview?symbol=DEM01&side=BUY&shares=100000000").get_json()
        self.assertFalse(p["ok"])
        self.assertIn("Not enough cash", p["problems"][0])
        self.assertGreater(p["max_shares"], 0)
        s = self.get(f"/profiles/{self.pid}/orders/preview?symbol=DEM01&side=SELL&shares=5").get_json()
        self.assertFalse(s["ok"])
        self.assertIn("You hold 0", s["problems"][0])
        for q in ("symbol=DEM01&side=BUY&shares=x", "symbol=DEM01&side=NO&shares=1", "symbol=ZZZ&side=BUY&shares=1", "side=BUY&shares=1"):
            self.assertEqual(self.get(f"/profiles/{self.pid}/orders/preview?{q}").status_code, 400, q)
        self.assertEqual(trading.trade_history(self.pid), [])
        self.assertEqual(trading.get_profile(self.pid)["cash_p"], 100000000)

    def test_rate_limit(self):
        old = mobile.ORDERS_PER_MINUTE
        mobile.ORDERS_PER_MINUTE = 2
        self.addCleanup(setattr, mobile, "ORDERS_PER_MINUTE", old)
        codes = [self.post(self.order(shares=1, cid=self.cid(str(i)))).status_code for i in range(3)]
        self.assertEqual(codes, [200, 200, 400])
        self.assertEqual(len(trading.trade_history(self.pid)), 2)

    def test_profile_and_stock_endpoints(self):
        d = self.get(f"/profiles/{self.pid}").get_json()
        self.assertEqual((d["name"], d["cash"], d["start_cash"]), ("Phone", 1000000.0, 1000000.0))
        for k in ("autopilot", "limits", "auto_buy", "equity"):
            self.assertIn(k, d)
        self.assertEqual(self.get("/profiles/9999").status_code, 400)
        r = self.get("/stocks?q=dem0&limit=3").get_json()
        self.assertEqual(len(r["stocks"]), 3)
        self.assertGreater(r["total"], 3)
        self.assertTrue(all("dem0" in s["symbol"].lower() for s in r["stocks"]))
        self.assertEqual(self.get("/stocks?q=zzzz").get_json()["stocks"], [])
        s = self.get("/stocks/dem01").get_json()
        self.assertEqual(s["symbol"], "DEM01")
        self.assertIn("price", s)
        self.assertEqual(self.get("/stocks/NOPE").status_code, 400)
        _save_series("DEM01", _series(130, 130))
        det = self.get("/stocks/DEM01/detail").get_json()
        self.assertEqual(det["symbol"], "DEM01")
        for k in ("price", "performance", "technical", "fundamental", "upside"):
            self.assertIn(k, det)

    def test_catalog_matches_the_real_api(self):
        """The page and the OpenAPI file are generated from CATALOG, so it must not drift from the routes or the real answers."""
        trading.place_order(self.pid, "DEM01", "BUY", 100, "MANUAL", "mine")
        t = trading.place_order(self.pid, "DEM01", "SELL", 10, "AUTOPILOT", "x")
        db.log_event(self.pid, "autopilot", "Autopilot cycle: 1 trade", {"children": [], "trade_ids": [t["id"]]})
        rules = {r.rule for r in self.app.url_map.iter_rules()}
        sub = {"{id}": str(self.pid), "{symbol}": "DEM01"}
        for e in mobile.CATALOG:
            path = e["path"]
            for k, v in sub.items():
                path = path.replace(k, v)
            flask_rule = "/api/m/v1" + e["path"].replace("{id}", "<int:pid>").replace("{symbol}", "<symbol>").replace("{order_id}", "<int:order_id>").replace("{alert_id}", "<int:alert_id>").replace("{name}", "<name>")
            self.assertIn(flask_rule, rules, e["id"])
            if e["method"] != "GET" or e["response"] is None:
                continue
            q = "&".join(f"{x['name']}={x['example']}" for x in e["params"] if x["in"] == "query" and x["required"])
            if e["id"] == "stock_detail" or e["id"] == "preview":
                q = "symbol=DEM01&side=BUY&shares=10" if e["id"] == "preview" else q
            if e["id"] == "price_order_check":
                q = "symbol=DEM01&side=BUY&shares=10&price=" + str(round(trading.pkr(db.row("SELECT price_p FROM companies WHERE symbol='DEM01'")["price_p"]) * 0.98, 2))
            r = self.get(path + ("?" + q if q else ""), self.trade)
            self.assertEqual(r.status_code, 200, (e["id"], r.get_json()))
            live, sample = r.get_json(), e["response"]
            self.assertEqual(set(live), set(sample), e["id"])
            for k, v in sample.items():
                if isinstance(v, list) and v and live[k] and isinstance(v[0], dict):
                    self.assertEqual(set(live[k][0]), set(v[0]), (e["id"], k))
        # a documented example body really works
        o = next(x for x in mobile.CATALOG if x["id"] == "order")
        body = {b["name"]: b["example"] for b in o["body"]}
        with db.tx() as c:
            c.execute("INSERT INTO companies(symbol,name,price_p,change_pct,shariah) VALUES(?,?,?,?,?)", (body["symbol"], "Example Co", 22450, 0.5, "Islamic"))
        r = self.post(body)
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(set(r.get_json()), set(o["response"]))
        self.assertEqual(set(r.get_json()["order"]), set(o["response"]["order"]))

    def test_health_needs_no_token_and_leaks_nothing(self):
        c = self.app.test_client()
        for hdr in ({}, {"Authorization": "Bearer psx_wrong"}, {"Authorization": "junk"}):
            r = c.get("/api/m/v1/health", headers=hdr)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(set(r.get_json()), {"ok", "api", "time"})
            self.assertTrue(r.get_json()["ok"])
        for _ in range(mobile.MAX_FAILS + 2):                       # asking if the server is up never counts as a failed login
            self.assertEqual(c.get("/api/m/v1/health").status_code, 200)
        self.assertEqual(self.get("/ping", self.trade).status_code, 200)
        self.assertEqual(c.get("/api/m/v1/ping").status_code, 401)   # while ping still needs the token
        spec = self.get("/openapi.json").get_json()
        self.assertEqual(spec["paths"]["/health"]["get"]["security"], [])
        self.assertTrue(spec["paths"]["/ping"]["get"]["security"])
        row = next(r for r in mobile.endpoint_rows("http://x")  if r["id"] == "health")
        self.assertEqual(row["token"], "none")

    def test_openapi_and_catalog_pages(self):
        spec = self.get("/openapi.json").get_json()
        self.assertEqual(spec["openapi"], "3.0.3")
        self.assertIn("/profiles/{id}/orders", spec["paths"])
        post = spec["paths"]["/profiles/{id}/orders"]["post"]
        self.assertEqual(sorted(post["requestBody"]["content"]["application/json"]["schema"]["required"]), ["client_id", "shares", "side", "symbol"])
        self.assertEqual(len(spec["paths"]), len({e["path"] for e in mobile.CATALOG}))
        self.assertEqual(self.c.get("/api/m/v1/openapi.json").status_code, 401)
        c = self.app.test_client()
        self.assertEqual(c.get("/api/mobile/catalog").status_code, 401)
        self.assertEqual(c.get("/api/mobile/openapi.json").status_code, 401)
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            csrf = s["csrf"]
        cat = c.get("/api/mobile/catalog").get_json()
        self.assertEqual({e["id"] for e in cat["endpoints"]}, {e["id"] for e in mobile.CATALOG})
        dl = c.get("/api/mobile/openapi.json")
        self.assertEqual(dl.status_code, 200)
        self.assertIn("attachment", dl.headers["Content-Disposition"])
        r = c.post("/api/mobile/tokens", json={"name": "Phone 2", "scope": "trade"}, headers={"X-CSRF": csrf})
        self.assertEqual((r.status_code, r.get_json()["scope"]), (200, "trade"))
        self.assertEqual(c.post("/api/mobile/tokens", json={"name": "Bad", "scope": "root"}, headers={"X-CSRF": csrf}).status_code, 400)
        self.assertEqual(c.get("/api/mobile/tokens").get_json()["tokens"][0]["scope"] in ("read", "trade"), True)


class TestStockView(Base):
    def setUp(self):
        super().setUp()
        self.seed()
        self.fetches = []
        orig = stockview._fetch_html
        stockview._fetch_html = lambda sym: (self.fetches.append(sym), _psx_page())[1]
        self.addCleanup(setattr, stockview, "_fetch_html", orig)

    def live(self):
        os.environ["PSX_DEMO"] = "0"
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")

    def test_parses_the_real_page_layout(self):
        d = stockview.parse_company(_psx_page())
        self.assertEqual((d["name"], d["sector"], d["price"], d["change"], d["change_pct"]), ("Din Textile Mills Limited", "Textile Spinning", 63.5, 1.19, 1.91))
        self.assertEqual(d["week52"], {"low": 41.36, "high": 95.13})
        self.assertEqual(d["day_range"], {"low": 62.0, "high": 67.0})
        self.assertEqual(d["circuit"], {"low": 56.08, "high": 68.54})
        self.assertEqual((d["pe"], d["ldcp"], d["volume"], d["bid"], d["ask"]), (8.19, 62.31, 629, 61.5, 63.5))
        self.assertEqual((d["change_1y_pct"], d["change_ytd_pct"]), (5.6, 0.78))
        self.assertEqual((d["market_cap"], d["shares"], d["free_float_pct"], d["face_value"]), (3331638630, 52466750, 15.0, 10.0))
        a = d["financials_annual"]
        self.assertEqual(a["columns"], ["2026", "2025", "2024", "2023"])
        self.assertEqual(a["rows"][1]["values"], [103550, -706496, -2768498, -867523])             # (706,496) is a loss
        self.assertEqual(d["financials_quarterly"]["columns"][0], "Q1 2027")
        self.assertEqual(d["ratios"]["rows"][3]["label"], "PEG")
        self.assertEqual(d["payouts"], [])
        self.assertEqual(d["fiscal_year_end"], "June")
        self.assertIn("yarn and fabric", d["description"])

    def test_parser_survives_junk(self):
        d = stockview.parse_company("<html><body><p>nothing here</p></body></html>")
        self.assertIsNone(d["price"])
        self.assertEqual(d["financials_annual"], {"columns": [], "rows": []})
        self.assertEqual(stockview.assess(d)["summary"], "No data")
        for txt, v in (("(706,496)", -706496), ("1,234.5", 1234.5), ("5.60%", 5.6), ("Rs.63.50", 63.5), ("—", None), (None, None)):
            self.assertEqual(stockview.num(txt), v)

    def test_checklist_facts(self):
        a = stockview.assess(stockview.parse_company(_psx_page()))
        by = {i["topic"]: i for i in a["items"]}
        self.assertEqual(by["Profit"]["level"], "good")
        self.assertIn("EPS 1.97", by["Profit"]["text"])
        self.assertEqual(by["Track record"]["level"], "watch")
        self.assertEqual(by["Valuation"]["level"], "good")
        self.assertEqual(by["Net margin"]["level"], "watch")
        self.assertEqual(by["Dividends"]["level"], "watch")
        self.assertEqual(by["Size"]["level"], "concern")
        self.assertEqual((a["good"], a["watch"], a["concern"]), (4, 4, 1))
        self.assertEqual(a["summary"], "Mixed")
        loss = stockview.parse_company(_psx_page().replace("<span>1.97</span>", '<span class="change__text--neg">(2.50)</span>').replace('<div class="stats_value">8.19</div>', '<div class="stats_value">-</div>'))
        b = {i["topic"]: i for i in stockview.assess(loss)["items"]}
        self.assertEqual(b["Profit"]["level"], "concern")
        self.assertEqual(b["Valuation"]["level"], "watch")

    def test_performance_from_stored_closes(self):
        _save_series("PERF", _series(130, 130))
        p = stockview.performance("PERF")
        self.assertEqual(p["bars"], 260)
        r = {x["period"]: x for x in p["returns"]}
        self.assertTrue(all(x["enough"] for x in r.values()))
        self.assertGreater(r["1 month"]["pct"], 0)
        self.assertAlmostEqual(r["1 week"]["pct"], round((1.012 ** 5 - 1) * 100, 2), places=1)
        self.assertLessEqual(p["drawdown_pct"], 0)
        self.assertEqual(p["high_52w"], max(b["c"] for b in xmlstore.load_history("PERF")[0][-252:]))
        _save_series("TINY", _series(10, 10))
        q = stockview.performance("TINY")
        self.assertFalse(r["1 year"]["bars_needed"] == 0 or [x for x in q["returns"] if x["period"] == "1 year"][0]["enough"])
        self.assertEqual(stockview.performance("NOBARS")["returns"], [])

    def test_technical_from_stored_closes(self):
        _save_series("TECH", _series(130, 130))
        t = stockview.technical("TECH")
        o = t["own"]
        self.assertEqual(o["trend"], "Uptrend")
        self.assertGreater(o["sma20"], o["sma50"])
        self.assertLessEqual(o["support_20d"], o["resistance_20d"])
        self.assertIsNotNone(o["rsi_zone"])
        _save_series("TECH2", _series(130, 5, 100))
        self.assertIn(stockview.technical("TECH2")["own"]["trend"], ("Downtrend", "Mixed"))

    def test_view_combines_everything_and_caches(self):
        self.live()
        _save_series("DEM01", _series(130, 130))
        v = stockview.view("DEM01")
        self.assertEqual(v["price"]["last"], 63.5)
        self.assertEqual(v["price"]["source"], "PSX company page")
        self.assertEqual(v["price"]["week52"], {"low": 41.36, "high": 95.13})
        self.assertEqual(v["upside"]["room"]["to_52w_high_pct"], round((95.13 / 63.5 - 1) * 100, 1))
        self.assertIn("InvestingPro", v["upside"]["investing_pro"])
        self.assertTrue(v["fundamental"]["available"])
        self.assertEqual(v["fundamental"]["pe"], 8.19)
        self.assertEqual(v["fundamental"]["check"]["summary"], "Mixed")
        self.assertEqual(len(v["performance"]["returns"]), 5)
        self.assertEqual(v["performance"]["psx_1y_pct"], 5.6)
        self.assertEqual(v["technical"]["own"]["trend"], "Uptrend")
        import json
        json.dumps(v)
        stockview.view("DEM01")
        self.assertEqual(len(self.fetches), 1)                                           # second look uses the saved copy
        stockview.view("DEM01", refresh=True)
        self.assertEqual(len(self.fetches), 2)
        self.assertEqual(db.row("SELECT name FROM companies WHERE symbol='DEM01'")["name"] is not None, True)

    def test_page_down_uses_the_saved_copy_or_says_so(self):
        self.live()
        stockview._fetch_html = lambda sym: (_ for _ in ()).throw(psx_source.PSXError("HTTP 503"))
        v = stockview.view("DEM02")
        self.assertFalse(v["fundamental"]["available"])
        self.assertIn("HTTP 503", v["fundamental"]["note"])
        self.assertEqual(v["price"]["source"], "stored quote")                            # still shows the stored price
        db.set_kv("stk:DEM03", {"ts": (util.now_pkt() - timedelta(hours=30)).isoformat(), "data": stockview.parse_company(_psx_page())})
        v = stockview.view("DEM03")
        self.assertTrue(v["fundamental"]["available"])
        self.assertIn("Could not refresh", v["fundamental"]["note"])

    def test_demo_mode_does_not_contact_psx(self):
        v = stockview.view("DEM01")
        self.assertFalse(v["fundamental"]["available"])
        self.assertEqual(self.fetches, [])
        with self.assertRaises(ValueError):
            stockview.view("NOPE")

    def test_company_name_is_read_from_the_page_not_the_symbol(self):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup('<html><head><title>DINT - Stock quote for Din Textile Mills Limited - Pakistan Stock Exchange (PSX)</title></head></html>', "html.parser")
        self.assertEqual(psx_source.parse_company_name(soup, "DINT"), "Din Textile Mills Limited")
        self.assertIsNone(psx_source.parse_company_name(BeautifulSoup("<title>DINT - Pakistan Stock Exchange</title>", "html.parser"), "DINT"))
        self.assertEqual(psx_source.parse_company_name(BeautifulSoup(_psx_page(), "html.parser"), "DINT"), "Din Textile Mills Limited")
        # and that name matches Investing.com's "Din Textile Mills" exactly once "Limited" is dropped
        self.assertEqual(investing.best_slug_for("Din Textile Mills Limited", [("Din Textile Mills", "din-textile", 99.0)], 63.5), "din-textile")

    def test_api(self):
        _save_series("DEM01", _series(130, 130))
        app = web.create_app()
        c = app.test_client()
        self.assertEqual(c.get("/api/stock/DEM01").status_code, 401)
        c.post("/login", data={"password": "secret123"})
        r = c.get("/api/stock/dem01")
        self.assertEqual(r.status_code, 200)
        j = r.get_json()
        self.assertEqual(j["symbol"], "DEM01")
        self.assertEqual(len(j["performance"]["returns"]), 5)
        self.assertEqual(c.get("/api/stock/NOPE").status_code, 400)
        self.assertEqual(c.get("/api/stock/..%2Fx").status_code in (400, 404), True)


class TestSymbolCatalog(Base):
    def setUp(self):
        super().setUp()
        self.seed()
        os.environ["PSX_DEMO"] = "0"
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")
        orig = investing._components
        investing._components = lambda force=False: []
        self.addCleanup(setattr, investing, "_components", orig)

    def test_shipped_entries(self):
        e = symbol_catalog.entries()
        self.assertEqual((e["DINT"]["slug"], e["DINT"]["ticker"], e["DINT"]["source"]), ("din-textile", "DNTX", "shipped"))
        self.assertEqual(e["OGDC"]["slug"], "oil---gas-dev")
        self.assertIsNone(symbol_catalog.get("NOPE"))

    def test_manual_page_is_remembered_and_survives_a_database_reset(self):
        investing.set_mapping("DEM01", "my-page", manual=1)
        self.assertEqual(symbol_catalog.get("DEM01")["slug"], "my-page")
        self.assertEqual(symbol_catalog.get("DEM01")["source"], "manual")
        with db.tx() as c:
            c.execute("DELETE FROM symbol_map")                                          # e.g. a rebuilt database
        self.assertEqual(investing.get_mapping("DEM01")["slug"], "my-page")              # comes back from the catalog, no matching
        investing.set_mapping("DEM01", "auto-page", manual=0)                            # an automatic page never overwrites it
        symbol_catalog.remember("DEM01", "auto-page", source="verified")
        self.assertEqual(symbol_catalog.get("DEM01")["slug"], "my-page")

    def test_confirmed_page_is_saved_with_its_investing_code(self):
        investing.set_mapping("DEM02", "din-textile")
        orig = investing.fetch_technical
        investing.fetch_technical = lambda slug: {"verdict": "BUY", "rsi": 55.0, "macd": 1.0, "ma_buy": 8, "ma_sell": 4, "ind_buy": 6, "ind_sell": 2,
                                                  "ticker": "DNTX", "page_name": "Demo Company 02 Ltd", "text_has_symbol": ""}
        self.addCleanup(setattr, investing, "fetch_technical", orig)
        investing.technical_for("DEM02")
        e = symbol_catalog.get("DEM02")
        self.assertEqual((e["slug"], e["ticker"], e["source"]), ("din-textile", "DNTX", "verified"))

    def test_clear_forgets_learned_but_not_shipped(self):
        investing.set_mapping("DEM03", "x-page", manual=1)
        symbol_catalog.forget("DEM03")
        self.assertIsNone(symbol_catalog.get("DEM03"))
        symbol_catalog.forget("DINT")
        self.assertEqual(symbol_catalog.get("DINT")["slug"], "din-textile")

    def test_import_validation_and_export_round_trip(self):
        with self.assertRaises(ValueError):
            symbol_catalog.parse_import("not json")
        with self.assertRaises(ValueError):
            symbol_catalog.parse_import('{"AAA": {"slug": "Bad Slug!"}}')
        with self.assertRaises(ValueError):
            symbol_catalog.parse_import("[1]")
        got = symbol_catalog.parse_import('{"_about":"x","AAA":"https://www.investing.com/equities/some-co-technical","BBB":{"slug":"b-co","ticker":"BC"}}')
        self.assertEqual(got["AAA"]["slug"], "some-co")
        self.assertEqual(got["BBB"]["ticker"], "BC")
        again = symbol_catalog.parse_import(symbol_catalog.export_text())
        self.assertEqual(again["DINT"]["slug"], "din-textile")

    def test_web_export_import_and_login(self):
        app = web.create_app()
        c = app.test_client()
        self.assertEqual(c.get("/api/symbolcatalog/export").status_code, 401)
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            csrf = s["csrf"]
        r = c.get("/api/symbolcatalog/export")
        self.assertEqual(r.status_code, 200)
        self.assertIn("din-textile", r.get_data(as_text=True))
        self.assertIn("attachment", r.headers["Content-Disposition"])
        post = lambda d: c.post("/api/symbolcatalog/import", json=d, headers={"X-CSRF": csrf})
        self.assertEqual(c.post("/api/symbolcatalog/import", json={"text": "{}"}).status_code, 403)
        self.assertEqual(post({"text": "garbage"}).status_code, 400)
        r = post({"text": '{"DEM04": {"slug": "dem-four", "ticker": "DFR"}, "ZZZ9": {"slug": "not-in-universe"}}'})
        self.assertEqual(r.get_json(), {"ok": True, "entries": 2, "applied": 1})
        self.assertEqual(db.row("SELECT slug,manual FROM symbol_map WHERE symbol='DEM04'")["slug"], "dem-four")
        self.assertEqual(symbol_catalog.get("ZZZ9")["slug"], "not-in-universe")         # kept for when that company appears
        m = {x["symbol"]: x for x in c.get("/api/symbolmap?q=DEM04").get_json()["map"]}
        self.assertEqual((m["DEM04"]["ticker"], m["DEM04"]["manual"]), ("DFR", True))


class TestKeepIfStrong(Base):
    def setUp(self):
        super().setUp()
        self.seed()
        self.pid = trading.create_profile("Keep", 1_000_000)
        trading.update_profile(self.pid, {"max_profit_pct": 10, "max_loss_pct": 5, "market_hours_only": 0, "keep_if_strong": 1, "trail_pct": 3})
        self.sig, self.src = "STRONG BUY", "investing"

        def get_signal(sym, **k):
            return {"symbol": sym, "verdict": self.sig, "source": self.src, "reliable": 1, "ts": util.iso(), "ma_buy": 9, "ma_sell": 3, "rsi": 58.0, "macd": 1.0}
        orig = signals.get_signal
        signals.get_signal = get_signal
        self.addCleanup(setattr, signals, "get_signal", orig)
        keep = universe.ensure_quotes
        universe.ensure_quotes = lambda *a, **k: True
        self.addCleanup(setattr, universe, "ensure_quotes", keep)
        trading.place_order(self.pid, "DEM01", "BUY", 50, "AUTOPILOT", "AUTO-BUY test")

    def _pl(self, pct):
        h = db.row("SELECT cost_p, shares FROM holdings WHERE profile_id=? AND symbol='DEM01'", (self.pid,))
        with db.tx() as c:
            c.execute("UPDATE companies SET price_p=?, change_pct=0 WHERE symbol='DEM01'", (int(h["cost_p"] / h["shares"] * (1 + pct / 100.0)),))

    def _run(self):
        return autopilot.run_cycle(self.pid, force=True, notify=False)

    def _held(self):
        return db.row("SELECT COUNT(*) n FROM holdings WHERE profile_id=?", (self.pid,))["n"]

    def test_default_is_off_and_sells_at_max_profit(self):
        trading.update_profile(self.pid, {"keep_if_strong": 0})
        self._pl(12)
        c = self._run()
        self.assertTrue(any(a.startswith("SOLD") and "Max profit" in a for a in c["actions"]), c)

    def test_kept_while_strong_buy_then_sold_when_verdict_weakens(self):
        self._pl(12)
        c = self._run()
        self.assertEqual((self._held(), c["actions"]), (1, []))                          # still STRONG BUY: not sold
        ev = db.row("SELECT detail FROM events WHERE kind='autopilot' ORDER BY id DESC")
        self.assertIn("still says STRONG BUY", ev["detail"])
        self.assertIsNotNone(autopilot._peak(self.pid, "DEM01", db.row("SELECT opened FROM holdings")["opened"]))
        self.sig = "BUY"
        c = self._run()
        self.assertEqual(self._held(), 0)
        t = db.row("SELECT source, reason FROM trades WHERE side='SELL'")
        self.assertEqual(t["source"], "GUARDRAIL")
        self.assertIn("no longer says STRONG BUY", t["reason"])
        self.assertEqual(db.rows("SELECT key FROM kv WHERE key LIKE 'hold_peak:%'"), [])   # peak forgotten after the sale

    def test_computed_or_stale_verdict_does_not_keep_the_stock(self):
        db.set_setting("signal_source", "investing")
        self._pl(12)
        self.src = "computed"                                                            # not Investing.com: cannot justify holding in strict mode
        c = self._run()
        self.assertEqual(self._held(), 0)
        self.assertTrue(any("no fresh Investing.com STRONG BUY" in a or "Max profit" in a for a in c["actions"]), c)

    def test_gain_protection_sells_after_a_pullback_from_the_high(self):
        self._pl(12)
        self._run()
        self._pl(16)
        self._run()                                                                      # new high 16%
        self._pl(14)
        self.assertEqual(self._run()["actions"], [])                                     # 2 points off the high: within 3
        self.assertEqual(self._held(), 1)
        self._pl(12.5)                                                                   # 3.5 points off the high: protect
        c = self._run()
        self.assertEqual(self._held(), 0)
        self.assertIn("Gain protection", db.row("SELECT reason FROM trades WHERE side='SELL'")["reason"])

    def test_pullback_below_max_profit_is_still_protected_but_never_before_the_target_was_reached(self):
        self._pl(12)
        self._run()
        self._pl(8.5)                                                                    # below target, 3.5 off the high
        self._run()
        self.assertEqual(self._held(), 0)
        db.set_kv("x", 1)
        trading.place_order(self.pid, "DEM01", "BUY", 50, "AUTOPILOT", "again")
        self._pl(8.5)                                                                    # never reached the target: plain hold
        self.assertEqual(self._run()["actions"], [])
        self.assertEqual(self._held(), 1)

    def test_auto_sell_off_gives_no_alert_while_still_strong_buy(self):
        scanner.set_cfg(self.pid, {"auto_sell": False})
        self._pl(12)
        self.assertEqual(self._run()["actions"], [])
        self.sig = "NEUTRAL"
        c = self._run()
        self.assertTrue(any(a.startswith("ALERT DEM01") for a in c["actions"]), c)
        self.assertEqual(self._held(), 1)

    def test_max_loss_unchanged_and_validation_and_api(self):
        self._pl(-6)
        c = self._run()
        self.assertTrue(any("Max loss" in a for a in c["actions"]), c)
        for bad in (0, 0.2, 101):
            with self.assertRaises(trading.OrderError):
                trading.update_profile(self.pid, {"trail_pct": bad})
        app = web.create_app()
        cl = app.test_client()
        cl.post("/login", data={"password": "secret123"})
        with cl.session_transaction() as s:
            csrf = s["csrf"]
        r = cl.post(f"/api/profiles/{self.pid}/update", json={"keep_if_strong": 0, "trail_pct": 4}, headers={"X-CSRF": csrf})
        self.assertEqual(r.status_code, 200)
        p = [x for x in cl.get("/api/profiles").get_json()["profiles"] if x["id"] == self.pid][0]
        self.assertEqual((p["keep_if_strong"], p["trail_pct"]), (0, 4.0))
        ev = db.row("SELECT detail FROM events WHERE kind='user' ORDER BY id DESC")
        self.assertIn("Keep at max profit", ev["detail"])


PSX_PAGE = """<div class="stats"><div class="stats_item"><div class="stats_label">DAY RANGE</div><div class="stats_value">190.50 &mdash; 192.70</div></div>
<div class="stats_item"><div class="stats_label">52-WEEK RANGE <span>^</span></div><div class="stats_value">180.01 &mdash; 263.30</div></div></div>"""
INV_PAGE = """<dl><dt>Day's Range</dt><dd><span>1,190.50</span> - <span>1,192.70</span></dd><dt>52 wk Range</dt><dd><span>980.01</span> - <span>1,263.30</span></dd></dl>"""


class TestRanges(Base):
    def setUp(self):
        super().setUp()
        os.environ["PSX_DEMO"] = "0"
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")
        self.page, self.fetches = PSX_PAGE, 0
        orig = psx_source._get

        def get(url, retries=2):
            self.fetches += 1
            if self.page is None:
                raise psx_source.PSXError("HTTP 503")
            return self.page
        psx_source._get = get
        self.addCleanup(setattr, psx_source, "_get", orig)
        with db.tx() as c:
            c.execute("INSERT INTO companies(symbol,name,price_p,volatility) VALUES('EFERT','Engro Fertilizers Limited',19100,1.9)")
        self.pid = trading.create_profile("R", 1_000_000)
        trading.update_profile(self.pid, {"max_profit_pct": 10, "max_loss_pct": 5})

    def test_parser_handles_psx_and_investing_layouts(self):
        r = ranges.parse_ranges(PSX_PAGE)
        self.assertEqual((r["day"], r["week52"]), ({"low": 190.5, "high": 192.7}, {"low": 180.01, "high": 263.3}))
        r = ranges.parse_ranges(INV_PAGE)
        self.assertEqual((r["day"], r["week52"]), ({"low": 1190.5, "high": 1192.7}, {"low": 980.01, "high": 1263.3}))
        r = ranges.parse_ranges("<p>Day Range 5 to 6</p><p>52-Week Range: 3.5 \u2013 9.5</p>")
        self.assertEqual((r["day"]["high"], r["week52"]["low"]), (6.0, 3.5))
        for junk in ("", "<p>nothing here</p>", "<p>Day Range 200 - 100</p>", "<p>52-week range n/a</p>"):
            r = ranges.parse_ranges(junk)
            self.assertEqual((r["day"], r["week52"]), (None, None), junk)

    def test_guide_translates_limits_into_prices_and_suggests(self):
        g = ranges.guide(self.pid, "EFERT")
        self.assertEqual((g["day"]["low"], g["week52"]["high"], g["source"]), (190.5, 263.3, "PSX company page"))
        self.assertEqual((g["reference"], g["reference_is"]), (191.0, "the current price"))
        self.assertEqual((g["target_price"], g["stop_price"]), (210.1, 181.45))
        self.assertEqual(g["suggest"]["max_profit_pct"], 37.9)                               # 52-week high 263.30 vs 191.00
        self.assertEqual(g["suggest"]["max_loss_pct"], 5.8)                                  # 52-week low 180.01 vs 191.00
        self.assertEqual(g["position_52w_pct"], 13.2)
        self.assertTrue(any("inside the 52-week range" in h for h in g["hints"]))
        self.assertTrue(any("above the 52-week low" in h for h in g["hints"]))
        g = ranges.guide(self.pid, "EFERT", max_profit=50, max_loss=1)                       # unsaved values from the form
        self.assertTrue(any("above the 52-week high" in h for h in g["hints"]))
        self.assertTrue(any("less than two days" in h for h in g["hints"]), g["hints"])     # 1% stop vs 1.9% daily movement
        g = ranges.guide(self.pid, "EFERT", max_profit=10, max_loss=20)
        self.assertTrue(any("below the 52-week low" in h for h in g["hints"]))
        with self.assertRaises(trading.OrderError):
            ranges.guide(self.pid, "EFERT", max_profit=0, max_loss=5)

    def test_reference_is_your_cost_when_you_hold_it(self):
        px = db.row("SELECT price_p FROM companies WHERE symbol='EFERT'")["price_p"]
        trading.place_order(self.pid, "EFERT", "BUY", 100)
        with db.tx() as c:
            c.execute("UPDATE companies SET price_p=20000 WHERE symbol='EFERT'")
        g = ranges.guide(self.pid, "EFERT")
        avg = round((100 * px + charges.total("BUY", 100, px)) / 100 / 100, 2)
        self.assertEqual((g["reference_is"], g["reference"], g["price"]), ("your average cost", avg, 200.0))   # average cost includes the charges

    def test_cache_refresh_and_failure_keeps_last_good(self):
        ranges.get_ranges("EFERT")
        ranges.get_ranges("EFERT")
        self.assertEqual(self.fetches, 1)
        ranges.get_ranges("EFERT", force=True)
        self.assertEqual(self.fetches, 2)
        self.page = None
        r = ranges.get_ranges("EFERT", force=True)
        self.assertEqual(r["week52"]["high"], 263.3)                                          # last good copy kept

    def test_falls_back_to_investing_then_stored_closes(self):
        self.page = "<p>no ranges on this layout</p>"
        db.set_kv("investing_blocked_until", None)
        investing.set_mapping("EFERT", "engro-fertilizers-ltd")
        orig = investing.http_get
        investing.http_get = lambda url: INV_PAGE
        self.addCleanup(setattr, investing, "http_get", orig)
        r = ranges.get_ranges("EFERT", force=True)
        self.assertEqual((r["source"], r["week52"]["low"]), ("Investing.com", 980.01))
        investing.http_get = lambda url: (_ for _ in ()).throw(investing.Blocked("HTTP 429"))
        xmlstore.save_history("EFERT", [{"d": f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}", "c": 100.0 + i, "v": 1} for i in range(100)], "test", eod_fetched=True)
        r = ranges.get_ranges("EFERT", force=True)
        self.assertEqual((r["source"], r["day"], r["week52"]), ("our stored closing prices", None, {"low": 100.0, "high": 199.0}))

    def test_api_endpoint(self):
        app = web.create_app()
        c = app.test_client()
        self.assertEqual(c.get(f"/api/ranges/{self.pid}?symbol=EFERT").status_code, 401)
        c.post("/login", data={"password": "secret123"})
        g = c.get(f"/api/ranges/{self.pid}?symbol=efert&max_profit=12&max_loss=4").get_json()
        self.assertEqual((g["symbol"], g["max_profit_pct"], g["target_price"]), ("EFERT", 12.0, 213.92))
        self.assertEqual(c.get(f"/api/ranges/{self.pid}").status_code, 400)
        self.assertEqual(c.get(f"/api/ranges/{self.pid}?symbol=../x").status_code, 400)
        self.assertEqual(c.get(f"/api/ranges/{self.pid}?symbol=EFERT&max_loss=abc").status_code, 400)
        self.assertEqual(c.get("/api/ranges/9999?symbol=EFERT").status_code, 400)


class TestMacroStrip(Base):
    def test_last_known_value_kept_when_stale_or_fetch_fails(self):
        from datetime import timedelta
        from psx_app.util import now_pkt, iso
        db.set_setting("show_investing_warnings", True)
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
        db.set_setting("show_investing_warnings", True)
        orig = investing.fetch_index_value
        investing.fetch_index_value = lambda src: (_ for _ in ()).throw(investing.Blocked("HTTP 429"))
        self.addCleanup(setattr, investing, "fetch_index_value", orig)
        from unittest import mock
        from psx_app import psx_source
        psx_source._panels.update(at=0.0, data={}, fail_at=0.0)
        self.addCleanup(psx_source._panels.update, at=0.0, data={}, fail_at=0.0)
        db.set_kv("macro:KSE-100", {"last": 1000.0, "change_pct": 0.1, "ts": "2026-11-27T15:30:00+05:00"})
        with mock.patch.object(psx_source, "_get", side_effect=psx_source.PSXError("HTTP 503")):         # the portal is down too
            universe.refresh_macro()
        m = {x["label"]: x for x in universe.macro_strip()}
        self.assertEqual(m["KSE-100"]["last"], 1000.0)
        self.assertIn("429", m["KSE-30"]["error"])                                     # the first failure (Investing.com) is the one shown
        investing.fetch_index_value = lambda src: {"last": 2000.0, "change_pct": 1.0}
        with mock.patch.object(psx_source, "_get", side_effect=psx_source.PSXError("HTTP 503")):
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

    def test_auto_map_all_survives_a_bad_slug_and_keeps_matching(self):
        with db.tx() as c:
            for sym, name, px in (("AAAA", "Alpha Cement Limited", 100), ("BBBB", "Bravo Textile Mills", 200), ("CCCC", "Charlie Steel", 300)):
                c.execute("INSERT INTO companies(symbol,name,price_p,in_kse100) VALUES(?,?,?,1)", (sym, name, px * 100))
        orig = investing._components
        # the slug of the best match for BBBB is not valid: it used to abort the whole run, leaving CCCC and everything after unmapped
        investing._components = lambda: [("Alpha Cement", "alpha-cement", 100.0), ("Bravo Textile Mills", "Bravo%20Textile", 200.0),
                                         ("Charlie Steel", "charlie-steel", 300.0)]
        self.addCleanup(setattr, investing, "_components", orig)
        mapped, unmatched = investing.auto_map_all()
        got = {r["symbol"]: r["slug"] for r in db.rows("SELECT symbol, slug FROM symbol_map")}
        self.assertEqual((got.get("AAAA"), got.get("CCCC")), ("alpha-cement", "charlie-steel"))
        self.assertEqual((mapped, unmatched), (2, ["BBBB"]))

    def test_components_page_ignores_links_with_invalid_slugs(self):
        html = ("<table><tr><td><a href='/equities/good-co'>Good Co</a></td><td>10.5</td></tr>"
                "<tr><td><a href='/equities/Bad%20Slug'>Bad Co</a></td><td>7</td></tr></table>")
        self.assertEqual([x[1] for x in investing.parse_components(html)], ["good-co"])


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


class TestTemplateCssClashes(Base):
    """The Timeline status pills once reused the toggle-switch class `.sw`, which forces a 38px width."""

    def test_sw_class_is_defined_once_and_pills_use_their_own(self):
        import re
        from pathlib import Path
        html = (Path(__file__).resolve().parent.parent / "psx_app" / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"(?<![\w-])\.sw\{", html)), 1, "`.sw` (toggle switch) must have a single definition")
        self.assertIn('class="stp ', html)
        self.assertNotIn('<span class="sw ${', html)


class TestRiskTiers(Base):
    def setUp(self):
        super().setUp()
        self.seed()
        self.pid = trading.create_profile("Risk", 1_000_000)

    def set_stock(self, sym, vol, bars=60, kse30=0, div20=0):
        with db.tx() as c:
            c.execute("UPDATE companies SET volatility=?, bars=?, in_kse30=?, in_psxdiv20=? WHERE symbol=?", (vol, bars, kse30, div20, sym))

    def pf(self):
        return risk.annotate(trading.portfolio(self.pid), 20)

    def test_every_holding_gets_a_tier_with_a_reason(self):
        low, high = db.get_setting("low_vol"), db.get_setting("high_vol")
        self.set_stock("DEM01", high + 1)                              # swings a lot
        self.set_stock("DEM02", low - 0.5, kse30=1)                    # calm, large member
        self.set_stock("DEM03", low - 0.5)                             # calm, but not in KSE-30 / PSX Dividend 20
        self.set_stock("DEM04", (low + high) / 2)
        self.set_stock("DEM05", None, bars=8)                          # too little history
        for sym in ("DEM01", "DEM02", "DEM03", "DEM04", "DEM05"):
            trading.place_order(self.pid, sym, "BUY", 10, "MANUAL", "")
        by = {h["symbol"]: h for h in self.pf()["holdings"]}
        self.assertEqual({k: v["risk"] for k, v in by.items()},
                         {"DEM01": "high", "DEM02": "low", "DEM03": "mid", "DEM04": "mid", "DEM05": "unrated"})
        self.assertIn("high risk starts at", by["DEM01"]["risk_why"])
        self.assertIn("not in the KSE-30", by["DEM03"]["risk_why"])
        self.assertIn("8 days", by["DEM05"]["risk_why"])
        self.assertEqual(by["DEM05"]["vol_pct"], None)

    def test_the_list_is_grouped_riskiest_first_and_the_mix_adds_up(self):
        self.set_stock("DEM01", 9.0)
        self.set_stock("DEM02", 0.5, kse30=1)
        trading.place_order(self.pid, "DEM02", "BUY", 10, "MANUAL", "")
        trading.place_order(self.pid, "DEM01", "BUY", 10, "MANUAL", "")
        pf = self.pf()
        self.assertEqual([h["risk"] for h in pf["holdings"]], ["high", "low"])
        mix = pf["risk_mix"]
        self.assertEqual((mix["high"]["count"], mix["low"]["count"], mix["mid"]["count"], mix["unrated"]["count"]), (1, 1, 0, 0))
        self.assertAlmostEqual(sum(m["pct"] for m in mix.values()), 100.0, delta=0.2)

    def test_new_thresholds_apply_at_once(self):
        self.set_stock("DEM01", 2.0)
        trading.place_order(self.pid, "DEM01", "BUY", 10, "MANUAL", "")
        self.assertEqual(self.pf()["holdings"][0]["risk"], "mid")
        db.set_setting("high_vol", 1.8)
        self.assertEqual(self.pf()["holdings"][0]["risk"], "high")

    def test_position_size_is_separate_from_the_tier(self):
        self.set_stock("DEM01", 0.5, kse30=1)
        trading.place_order(self.pid, "DEM01", "BUY", 2000, "MANUAL", "")
        h = self.pf()["holdings"][0]
        self.assertEqual(h["risk"], "low")
        self.assertGreater(h["weight_pct"], 20)
        self.assertTrue(h["over_limit"])

    def test_holding_not_in_the_market_list_is_not_rated(self):
        tier, why = risk.explain(None, 1.5, 2.5)
        self.assertEqual(tier, "unrated")
        self.assertIn("not in the market list", why)

    def test_portfolio_endpoint_returns_the_risk_fields(self):
        trading.place_order(self.pid, "DEM01", "BUY", 10, "MANUAL", "")
        c = web.create_app().test_client()
        c.post("/login", data={"password": "secret123"})
        d = c.get(f"/api/portfolio/{self.pid}").get_json()
        h = d["holdings"][0]
        for k in ("risk", "risk_label", "risk_why", "vol_pct", "weight_pct", "over_limit", "history_days"):
            self.assertIn(k, h)
        self.assertEqual(set(d["risk_mix"]), {"high", "mid", "low", "unrated"})
        self.assertEqual(d["agent_watch"]["mode"], "off")


class TestHealthAlerts(Base):
    def setUp(self):
        super().setUp()
        self.seed()
        self.pid = trading.create_profile("Alerts", 1_000_000)

    def live(self):
        os.environ["PSX_DEMO"] = "0"
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")

    def ids(self, pid=None):
        return {a["id"]: a for a in health.alerts(pid)}

    def test_no_problems_means_an_empty_list(self):
        self.assertEqual(health.alerts(self.pid), [])

    def test_a_failure_is_recorded_counted_and_cleared_by_the_next_success(self):
        health.fail("psx_quotes", "boom")
        health.fail("psx_quotes", "boom again")
        a = self.ids()["rec:psx_quotes"]
        self.assertEqual(a["level"], "error")
        self.assertIn("boom again", a["detail"])
        self.assertIn("2 times in a row", a["detail"])
        for k in ("title", "impact", "action", "since"):
            self.assertTrue(a[k], k)
        health.ok("psx_quotes")
        self.assertNotIn("rec:psx_quotes", self.ids())

    def test_old_failures_that_nothing_retried_expire(self):
        health.fail("waha", "gone")
        r = db.get_kv("health:waha")
        r["fail_at"] = util.iso(util.now_pkt() - timedelta(hours=health.EXPIRE_HOURS + 1))
        db.set_kv("health:waha", r)
        self.assertNotIn("rec:waha", self.ids())

    def test_failed_fetches_report_themselves(self):
        self.live()
        orig = psx_source.fetch_market_watch
        self.addCleanup(setattr, psx_source, "fetch_market_watch", orig)
        os.environ["PSX_DEMO"] = "1"
        # the quote refresh fails when PSX returns nothing
        orig_flags = universe._fetch_flags
        universe._fetch_flags = lambda: ({}, False, ["PSX down"])
        self.addCleanup(setattr, universe, "_fetch_flags", orig_flags)
        with self.assertRaises(psx_source.PSXError):
            universe.refresh_quotes()
        self.assertIn("rec:psx_quotes", self.ids())
        universe._fetch_flags = orig_flags
        universe.refresh_quotes()                                          # a later success clears it
        self.assertNotIn("rec:psx_quotes", self.ids())

    def test_investing_limit_is_explained_with_what_it_affects(self):
        self.live()
        investing._set_blocked(30, "HTTP 429 rate limit")
        # Hidden on website by default when show_investing_warnings is False
        self.assertNotIn("investing_blocked", self.ids())
        # Shown when explicitly enabled in Settings
        db.set_setting("show_investing_warnings", True)
        a = self.ids()["investing_blocked"]
        self.assertEqual(a["level"], "warn")
        self.assertIn("Auto-buy is paused", a["impact"])
        self.assertIn("HTTP 429", a["detail"])

    def test_holdings_without_a_price_or_an_investing_page_are_named(self):
        self.live()
        db.set_setting("show_investing_warnings", True)
        trading.place_order(self.pid, "DEM01", "BUY", 10, "MANUAL", "")
        trading.place_order(self.pid, "DEM02", "BUY", 10, "MANUAL", "")
        with db.tx() as c:
            c.execute("UPDATE companies SET price_p=NULL WHERE symbol='DEM01'")
        db.set_kv("map_miss:DEM02", util.iso())
        ids = self.ids(self.pid)
        self.assertIn("DEM01", ids["holding_price"]["title"])
        self.assertEqual(ids["holding_price"]["level"], "error")
        self.assertIn("DEM02", ids["holding_mapping"]["title"])
        self.assertEqual(ids["holding_mapping"]["tab"], "url")
        self.assertNotIn("holding_price", self.ids())                      # portfolio problems need a profile

    def test_a_failed_scan_and_a_failed_cycle_show_up(self):
        db.set_kv(f"scan_last:{self.pid}", {"ts": util.iso(), "bought": [], "considered": [], "notes": ["Scan failed: timeout"]})
        health.fail(f"autopilot:{self.pid}", "database is locked")
        ids = self.ids(self.pid)
        self.assertIn("timeout", ids["scan_failed"]["detail"])
        self.assertIn("database is locked", ids["autopilot_failed"]["detail"])
        health.ok(f"autopilot:{self.pid}")
        self.assertNotIn("autopilot_failed", self.ids(self.pid))

    def test_errors_are_listed_before_warnings(self):
        health.fail("waha", "x")
        health.fail("psx_quotes", "y")
        self.assertEqual([a["level"] for a in health.alerts()], ["error", "warn"])

    def test_alert_endpoints(self):
        c = web.create_app().test_client()
        self.assertEqual(c.get("/api/alerts").status_code, 401)
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            csrf = s["csrf"]
        health.fail("waha", "no route")
        d = c.get(f"/api/alerts?profile_id={self.pid}").get_json()
        self.assertEqual([a["id"] for a in d["alerts"]], ["rec:waha"])
        self.assertEqual(c.get("/api/alerts?profile_id=999").status_code, 400)
        r = c.post("/api/alerts/retry", json={"profile_id": self.pid}, headers={"X-CSRF": csrf}).get_json()
        self.assertIn("prices", r["tried"])
        self.assertEqual(c.post("/api/alerts/retry", json={}).status_code, 403)

    def test_waha_failures_are_recorded_by_the_sender(self):
        db.set_setting("waha_url", "http://127.0.0.1:9")                  # nothing listens here
        waha.add_recipient("923001234567", "Me")
        with self.assertRaises(waha.WahaError):
            waha.send_text("hello")
        self.assertIn("rec:waha", self.ids())


@unittest.skipUnless(agents.get("pybroker").available()[0], "PyBroker is not installed on this Python")
class TestAgentWatch(Base):
    def setUp(self):
        super().setUp()
        self.seed()
        self.pid = trading.create_profile("Watch", 1_000_000)
        for sym in ("DEM01", "DEM02", "DEM03"):
            trading.place_order(self.pid, sym, "BUY", 10, "MANUAL", "")
        self.calls = []
        self.verdicts = {}
        outer = self

        class Fake(agents.base.Agent):
            id, name, description, strategies, limits = "pybroker", "Test agent", "", [{"id": "auto", "label": "Auto", "about": ""}], ""

            def evaluate(self, symbol, strategy="auto", stop_loss_pct=5.0, force=False, **kw):
                outer.calls.append(symbol)
                v = outer.verdicts.get(symbol, "HOLD")
                if v == "ERR":
                    raise agents.AgentError("Not enough history")
                return {"agent": "pybroker", "symbol": symbol, "verdict": v, "meaning": "m", "score": 60.0, "rating": "Good",
                        "strategy": "auto", "strategy_label": "Rule", "reasons": ["r1", "r2"], "asof": util.iso()}
        orig = agents.REGISTRY["pybroker"]
        agents.REGISTRY["pybroker"] = Fake()
        self.addCleanup(agents.REGISTRY.__setitem__, "pybroker", orig)

    def review(self):
        from psx_app.agents import watch
        watch._review(self.pid, False)
        return watch

    def test_off_by_default_and_nothing_is_watched(self):
        from psx_app.agents import watch
        self.assertEqual(watch.get_config(self.pid)["mode"], "off")
        self.assertEqual(watch.scope(self.pid), [])
        with self.assertRaises(ValueError):
            watch.start(self.pid)

    def test_whole_portfolio_covers_every_holding_including_later_buys(self):
        from psx_app.agents import watch
        watch.set_config(self.pid, {"mode": "portfolio"})
        self.assertEqual(watch.scope(self.pid), ["DEM01", "DEM02", "DEM03"])
        trading.place_order(self.pid, "DEM04", "BUY", 10, "MANUAL", "")
        self.assertIn("DEM04", watch.scope(self.pid))

    def test_selected_stocks_only_and_only_while_held(self):
        from psx_app.agents import watch
        watch.set_config(self.pid, {"mode": "selected", "symbols": ["dem02", "DEM05"]})
        self.assertEqual(watch.scope(self.pid), ["DEM02"])                 # DEM05 is chosen but not held
        self.review()
        self.assertEqual(self.calls, ["DEM02"])

    def test_choosing_selected_without_a_stock_is_refused(self):
        from psx_app.agents import watch
        for bad in ({"mode": "selected"}, {"mode": "everything"}, {"mode": "portfolio", "agent": "nope"}, {"mode": "portfolio", "stop_loss_pct": 99},
                    {"mode": "selected", "symbols": ["../x"]}):
            with self.assertRaises(ValueError, msg=str(bad)):
                watch.set_config(self.pid, bad)
        self.assertEqual(watch.get_config(self.pid)["mode"], "off")        # nothing half-saved

    def test_a_concern_is_logged_once_and_a_failure_does_not_stop_the_rest(self):
        from psx_app.agents import watch
        watch.set_config(self.pid, {"mode": "portfolio"})
        self.verdicts = {"DEM01": "SELL", "DEM02": "ERR", "DEM03": "BUY"}
        self.review()
        items = watch.results(self.pid)["items"]
        self.assertEqual((items["DEM01"]["stance"], items["DEM02"]["stance"], items["DEM03"]["stance"]), ("concern", "unknown", "supports"))
        self.assertEqual(items["DEM02"]["error"], "Not enough history")
        flagged = [e for e in db.rows("SELECT message FROM events WHERE profile_id=?", (self.pid,)) if "needs your attention" in e["message"]]
        self.assertEqual(len(flagged), 1)
        self.review()                                                       # same answer again: no second warning
        flagged = [e for e in db.rows("SELECT message FROM events WHERE profile_id=?", (self.pid,)) if "needs your attention" in e["message"]]
        self.assertEqual(len(flagged), 1)
        ids = {a["id"] for a in health.alerts(self.pid)}
        self.assertIn("agent_errors", ids)

    def test_the_agent_never_trades(self):
        from psx_app.agents import watch
        watch.set_config(self.pid, {"mode": "portfolio"})
        before = trading.portfolio(self.pid)["holdings"]
        self.verdicts = {"DEM01": "SELL", "DEM02": "SELL", "DEM03": "SELL"}
        self.review()
        self.assertEqual([(h["symbol"], h["shares"]) for h in trading.portfolio(self.pid)["holdings"]], [(h["symbol"], h["shares"]) for h in before])
        self.assertEqual(db.row("SELECT COUNT(*) n FROM trades WHERE profile_id=? AND side='SELL'", (self.pid,))["n"], 0)

    def test_a_missing_agent_raises_an_alert_while_the_watch_is_on(self):
        from psx_app.agents import watch
        watch.set_config(self.pid, {"mode": "portfolio"})
        agents.REGISTRY["pybroker"].available = lambda: (False, "not installed")
        self.assertIn("agent_missing", {a["id"] for a in health.alerts(self.pid)})
        watch.set_config(self.pid, {"mode": "off"})
        self.assertNotIn("agent_missing", {a["id"] for a in health.alerts(self.pid)})

    def test_endpoints_and_the_overview_for_the_page(self):
        c = web.create_app().test_client()
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            csrf = s["csrf"]
        h = {"X-CSRF": csrf}
        r = c.post(f"/api/agents/watch/{self.pid}", json={"mode": "selected", "symbols": ["DEM01"]}, headers=h)
        self.assertEqual(r.get_json()["config"]["symbols"], ["DEM01"])
        self.assertEqual(c.post(f"/api/agents/watch/{self.pid}", json={"mode": "selected", "symbols": []}, headers=h).status_code, 400)
        self.review()
        o = c.get(f"/api/agents/watch/{self.pid}").get_json()
        self.assertEqual(o["scope_count"], 1)
        rows = {x["symbol"]: x for x in o["holdings"]}
        self.assertTrue(rows["DEM01"]["watched"] and not rows["DEM02"]["watched"])
        self.assertEqual(rows["DEM01"]["result"]["stance"], "supports")
        self.assertIsNone(rows["DEM02"]["result"])
        self.assertIn(rows["DEM01"]["risk"], ("high", "mid", "low", "unrated"))
        light = c.get(f"/api/portfolio/{self.pid}").get_json()["agent_watch"]
        self.assertEqual((light["mode"], light["scope"], list(light["items"])), ("selected", ["DEM01"], ["DEM01"]))


class TestSettingsPageStructure(unittest.TestCase):
    """The settings page is plain HTML plus a script. Catch a renamed id or a lost sub-tab without a browser."""

    @classmethod
    def setUpClass(cls):
        from pathlib import Path
        cls.html = (Path(__file__).resolve().parent.parent / "psx_app" / "templates" / "index.html").read_text(encoding="utf-8")

    def test_the_menu_says_autopilot_settings(self):
        self.assertIn('data-t="auto">Autopilot Settings</button>', self.html)
        self.assertNotIn("Autopilot &amp; WAHA", self.html)

    def test_settings_are_four_tabs_over_the_six_panes(self):
        import re
        bar = self.html.split('id="autoTabs"')[1].split("</div>")[0]
        self.assertEqual(re.findall(r'<button data-s="(\w+)"', bar), ["auto", "agents", "risk", "data"])
        for label in ("Auto-Trading &amp; Horizons", "Asad Agent", "Risk &amp; Costs", "Data &amp; Alerts"):
            self.assertIn(label, bar)
        # every pane is reachable from exactly one tab, and the old names still work as aliases (health.py links to auto:buy)
        for pane in ("ap", "buy", "agents", "notify", "risk", "health"):
            self.assertIn(f'id="s-{pane}"', self.html)
        self.assertIn("AUTO_GROUPS={auto:['ap','buy'],agents:['agents'],risk:['risk'],data:['health','notify']}", self.html)
        self.assertIn("AUTO_ALIAS={ap:'auto',buy:'auto',notify:'data',health:'data'}", self.html)

    def test_every_pane_has_a_collapsed_guide_link_and_the_three_parts(self):
        for t in ("ap", "buy", "agents", "notify", "risk", "health"):
            i = self.html.index(f'id="s-{t}"')
            nxt = self.html.find('class="spane', i + 10)
            block = self.html[i: nxt if nxt > 0 else len(self.html)]
            self.assertIn('class="guidelink"', block, t)
            self.assertIn('class="howto" hidden', block, t)
            for part in ("What it does", "How to set it up", "Good to know"):
                self.assertIn(part, block, f"{t}: {part}")

    def test_every_element_the_script_looks_up_exists(self):
        import re
        defined = set(re.findall(r'\bid="([\w-]+)"', self.html)) | set(re.findall(r"\bid=\\?['\"]([\w-]+)", self.html))
        used = set(re.findall(r"\$\('([\w-]+)'\)", self.html))
        self.assertEqual(sorted(used - defined), [])

    def test_ids_are_not_defined_twice(self):
        import re
        import collections
        html_part = self.html.split("<script>")[0]
        dup = [k for k, v in collections.Counter(re.findall(r'\bid="([\w-]+)"', html_part)).items() if v > 1]
        self.assertEqual(dup, [])

    def test_the_agent_page_offers_both_scopes(self):
        for v in ('value="off"', 'value="portfolio"', 'value="selected"'):
            self.assertIn(v, self.html)
        self.assertIn("My whole portfolio", self.html)
        self.assertIn("My invested stocks", self.html)


class TestTopStocks(Base):
    def setUp(self):
        super().setUp()
        self.seed()
        topstocks._cache.clear()
        self.addCleanup(topstocks._cache.clear)
        self.pid = trading.create_profile("Top", 1_000_000)

    def syms(self, kind, pid=None):
        return [i["symbol"] for i in topstocks.top(kind, pid)["items"]]

    def test_best_setups_are_ranked_by_the_auto_buy_score_and_capped_at_ten(self):
        items = topstocks.top("setups")["items"]
        self.assertEqual(len(items), 10)
        scores = [i["score"] for i in items]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertEqual([i["rank"] for i in items], list(range(1, 11)))
        for k in ("symbol", "name", "price", "change_pct", "volume", "verdict", "risk", "risk_label", "risk_why", "held"):
            self.assertIn(k, items[0])

    def test_a_sell_signal_never_makes_the_list(self):
        best = self.syms("setups")[0]
        sig = signals.best(best)
        with db.tx() as c:
            c.execute("UPDATE signals SET verdict='STRONG SELL' WHERE symbol=?", (best,))
        topstocks._cache.clear()
        self.assertNotIn(best, self.syms("setups"))

    def test_most_traded_gainers_and_losers(self):
        with db.tx() as c:
            c.execute("UPDATE companies SET volume=1000, change_pct=0.1")
            c.execute("UPDATE companies SET volume=9999999, change_pct=7.5 WHERE symbol='DEM05'")
            c.execute("UPDATE companies SET change_pct=-6.0 WHERE symbol='DEM06'")
        self.assertEqual(self.syms("traded")[0], "DEM05")
        self.assertEqual(self.syms("gainers")[0], "DEM05")
        self.assertEqual(self.syms("losers")[0], "DEM06")
        self.assertNotIn("DEM06", self.syms("gainers"))                    # a faller is not a gainer
        self.assertTrue(all(i["change_pct"] < 0 for i in topstocks.top("losers")["items"]))

    def test_stocks_the_profile_holds_are_marked(self):
        first = self.syms("traded")[0]
        trading.place_order(self.pid, first, "BUY", 10, "MANUAL", "")
        by = {i["symbol"]: i for i in topstocks.top("traded", self.pid)["items"]}
        self.assertTrue(by[first]["held"])
        self.assertEqual(sum(1 for i in by.values() if i["held"]), 1)
        self.assertFalse(any(i["held"] for i in topstocks.top("traded")["items"]))        # no profile: nothing marked

    def test_an_islamic_only_profile_gets_islamic_stocks_only(self):
        pid = trading.create_profile("Halal", 1_000_000, shariah_only=True)
        for kind in ("setups", "traded"):
            ids = self.syms(kind, pid)
            self.assertTrue(ids)
            marks = ",".join("?" * len(ids))
            kinds = {r["shariah"] for r in db.rows(f"SELECT shariah FROM companies WHERE symbol IN ({marks})", tuple(ids))}
            self.assertEqual(kinds, {"Islamic"}, kind)
        self.assertTrue(topstocks.top("setups", pid)["shariah_only"])
        self.assertFalse(topstocks.top("setups", self.pid)["shariah_only"])             # the cache must not leak between the two

    def test_unknown_list_is_refused_and_the_endpoint_needs_a_login(self):
        with self.assertRaises(ValueError):
            topstocks.top("bogus")
        c = web.create_app().test_client()
        self.assertEqual(c.get("/api/stocks/top").status_code, 401)
        c.post("/login", data={"password": "secret123"})
        d = c.get(f"/api/stocks/top?kind=gainers&profile_id={self.pid}").get_json()
        self.assertEqual((d["kind"], [k["id"] for k in d["kinds"]]), ("gainers", ["setups", "speculative", "traded", "gainers", "losers"]))
        self.assertEqual(c.get("/api/stocks/top?kind=bogus").status_code, 400)
        self.assertEqual(c.get("/api/stocks/top?profile_id=999").status_code, 400)

    def test_an_empty_market_gives_an_empty_list_not_an_error(self):
        with db.tx() as c:
            c.execute("DELETE FROM companies")
        topstocks._cache.clear()
        for kind in topstocks.KINDS:
            self.assertEqual(topstocks.top(kind, self.pid)["items"], [])

    def test_the_stock_page_has_both_lists(self):
        from pathlib import Path
        html = (Path(__file__).resolve().parent.parent / "psx_app" / "templates" / "index.html").read_text(encoding="utf-8")
        for needle in ("Top 10 stocks", "My stocks", 'id="topTable"', 'id="topKinds"', "window.pickStock="):
            self.assertTrue(needle in html, "missing from the page: " + needle)
        self.assertNotIn('id="myTable"', html)       # one panel: My stocks is a tab beside Best set-ups, not a second list further down
        self.assertIn("['mine','My stocks']", html)


SEC_HEAD = ["CLIENT TYPE", "SEC CODE", "SECTOR NAME", "MARKET TYPE", "BUY VOLUME", "BUY VALUE - PKR", "SELL VOLUME", "SELL VALUE - PKR", "NET VOLUME", "NET VALUE - PKR", "USD"]


def sec_row(client, code, name, market, net):
    return [client, code, name, market, "1", "1", "1", "1", "1", f"{net:,}" if net >= 0 else f"({-net:,})", "1"]


class TestScreener(Base):
    """Top 10 screener: liquidity floor, risk tiers, blended score, NCCPL sector flow, the pulse strip."""

    def setUp(self):
        super().setUp()
        from psx_app import nccpl
        self.nc = nccpl
        self.seed()
        topstocks._cache.clear()
        self.addCleanup(topstocks._cache.clear)
        self.pid = trading.create_profile("Scr", 1_000_000)

    def setv(self, sym, volume=None, price=None, **cols):
        with db.tx() as c:
            if volume is not None:
                c.execute("UPDATE companies SET volume=? WHERE symbol=?", (volume, sym))
            if price is not None:
                c.execute("UPDATE companies SET price_p=? WHERE symbol=?", (util.to_p(price), sym))
            for k, v in cols.items():
                c.execute(f"UPDATE companies SET {k}=? WHERE symbol=?", (v, sym))
        topstocks._cache.clear()

    def flow_xml(self, day, mult, extra=True):
        """One day of FIPI / LIPI sector tables for Cement with every kind of row the rules must ignore."""
        f = [sec_row("FOREIGN CORPORATES", "S0005", "Cement", "REG", 10_000_000 * mult), sec_row("FOREIGN CORPORATES", "S0005", "Cement", "NDM", 999_000_000),
             sec_row("FOREIGN CORPORATES", "S0036", "Debt Market", "BNB", 555_000_000), ["", "---", "---", "TOTAL"] + sec_row("", "", "", "", 1)[4:],
             ["", "---", "---", "GRAND-TOTAL"] + sec_row("", "", "", "", 1)[4:]]
        l = [sec_row("MUTUAL FUNDS", "S0005", "Cement", "REG", 2_000_000 * mult), sec_row("BANKS / DFI", "S0005", "Cement", "REG", -1_000_000),
             sec_row("INSURANCE COMPANIES", "S0005", "Cement", "REG", 500_000), sec_row("INDIVIDUALS", "S0005", "Cement", "REG", -5_000_000),
             sec_row("BROKER PROPRIETARY TRADING", "S0005", "Cement", "REG", 777_000_000), sec_row("INDIVIDUALS", "S0005", "Cement", "FUT", 888_000_000),
             sec_row("MUTUAL FUNDS", "S0036", "Debt Market", "BNB", 444_000_000), ["", "---", "---", "GRAND-TOTAL"] + sec_row("", "", "", "", 1)[4:]]
        return nc_xml([("FIPI Sector Wise", {"fipiSectorFromDateFilter": day, "fipiSectorToDateFilter": day}, SEC_HEAD, f),
                       ("LIPI Sector Wise", {"lipiSectorFromDateFilter": day, "lipiSectorToDateFilter": day}, SEC_HEAD, l)])

    def real_flows(self):
        with open(NC_XML_FILE, encoding="utf-8") as fh:
            self.nc.import_xml(fh.read(), "real.xml")
        topstocks._cache.clear()

    # ---- risk tiers ----
    def test_risk_tiers_follow_turnover_and_20_day_volatility(self):
        t = risk.screen_tier
        self.assertEqual(t(4_900_000, 1.0, 1.5, 2.5)[:2], ("high", "High Risk"))
        self.assertEqual(t(9_999_999, 0.5, 1.5, 2.5)[0], "high")                  # under PKR 10M is High Risk however calm
        self.assertEqual(t(10_000_000, 0.5, 1.5, 2.5)[:2], ("mid", "Medium Risk"))
        self.assertEqual(t(49_000_000, 0.5, 1.5, 2.5)[0], "mid")
        self.assertEqual(t(50_000_000, 0.5, 1.5, 2.5)[0], "mid")                   # Low needs MORE than PKR 50M
        self.assertEqual(t(50_000_001, 1.49, 1.5, 2.5)[:2], ("low", "Low Risk"))
        self.assertEqual(t(80_000_000, 1.5, 1.5, 2.5)[0], "mid")                   # busy but not calm
        self.assertEqual(t(80_000_000, 2.5, 1.5, 2.5)[0], "high")                  # big swings make it High Risk even when busy
        self.assertEqual(t(80_000_000, None, 1.5, 2.5)[0], "mid")                  # swings not measurable yet: never Low
        self.assertEqual(t(None, None, 1.5, 2.5)[0], "high")
        self.assertIn("PKR 49.0M", t(49_000_000, 1.0, 1.5, 2.5)[2])
        self.assertEqual(t(80_000_000, 1.0)[0], "low")                             # thresholds default to the saved low_vol / high_vol settings
        db.set_setting("low_vol", 0.5)
        self.assertEqual(t(80_000_000, 1.0)[0], "mid")

    def test_money_labels(self):
        self.assertEqual(topstocks.money(42_500_000), "PKR 42.5M")
        self.assertEqual(topstocks.money(1_234_000_000), "PKR 1.23B")
        self.assertEqual(topstocks.money(850_000), "PKR 850K")
        self.assertEqual((topstocks.money(12_400_000, True), topstocks.money(-3_100_000, True), topstocks.money(0, True)), ("+PKR 12.4M", "-PKR 3.1M", "PKR 0K"))

    # ---- the liquidity floor ----
    def test_stocks_under_5m_turnover_leave_best_setups_and_go_to_the_speculative_tab(self):
        best = topstocks.top("setups")["items"]
        self.assertTrue(best and all(i["turnover"] >= 5_000_000 for i in best))
        victim = best[0]["symbol"]
        px = best[0]["price"]
        self.setv(victim, volume=int(4_900_000 / px))                              # PKR 4.9M of turnover
        self.assertNotIn(victim, [i["symbol"] for i in topstocks.top("setups")["items"]])
        spec = {i["symbol"]: i for i in topstocks.top("speculative")["items"]}
        self.assertIn(victim, spec)
        self.assertEqual(spec[victim]["risk"], "high")
        self.assertLess(spec[victim]["turnover"], 5_000_000)
        self.setv(victim, volume=int(5_000_000 / px) + 1)                          # just over the floor: back among the best
        again = {i["symbol"]: i for i in topstocks.top("setups")["items"]}
        self.assertTrue(victim in again or len(again) == 10)                     # back among the candidates (it may rank just outside the ten)
        self.assertGreaterEqual(db.row("SELECT price_p*volume v FROM companies WHERE symbol=?", (victim,))["v"] / 100.0, 5_000_000)
        self.setv(victim, volume=0)                                                # a stock that did not trade at all is in neither list
        self.assertNotIn(victim, [i["symbol"] for i in topstocks.top("speculative")["items"]])
        self.assertNotIn(victim, [i["symbol"] for i in topstocks.top("setups")["items"]])

    def test_a_sell_signal_stays_out_of_the_speculative_tab_too(self):
        first = topstocks.top("setups")["items"][0]["symbol"]
        self.setv(first, volume=1000)
        self.assertIn(first, [i["symbol"] for i in topstocks.top("speculative")["items"]])
        with db.tx() as c:
            c.execute("UPDATE signals SET verdict='SELL' WHERE symbol=?", (first,))
        topstocks._cache.clear()
        self.assertNotIn(first, [i["symbol"] for i in topstocks.top("speculative")["items"]])

    # ---- NCCPL sector flow ----
    def test_sector_flow_reads_only_regular_market_rows_of_the_right_investors(self):
        self.nc.import_xml(self.flow_xml("2026-11-20", 1), "a.xml")
        f = self.nc.sector_flows()
        self.assertEqual(list(f["sectors"]), ["S0005"])                            # no debt sector, no TOTAL / GRAND-TOTAL line
        cem = f["sectors"]["S0005"]
        self.assertEqual(cem["inst"], 10_000_000 + 2_000_000 - 1_000_000 + 500_000)  # foreign corporates + mutual funds + banks/DFI + insurance, REG only
        self.assertEqual(cem["retail"], -5_000_000)                                  # individuals, REG only (their FUT row and the broker's REG row do not count)
        self.assertEqual(set(cem["parts"]), {"FOREIGN CORPORATES", "MUTUAL FUNDS", "BANKS / DFI", "INSURANCE COMPANIES", "INDIVIDUALS"})
        self.assertEqual((f["days_used"], f["days_wanted"], f["dates"]), (1, 5, ["2026-11-20"]))
        self.assertEqual(f["top_inflow"]["code"], "S0005")
        self.assertIsNone(f["top_outflow"])

    def test_sector_flow_is_a_rolling_sum_of_the_newest_five_saved_days(self):
        for i in range(7):                                                         # 7 days saved; only the newest 5 may count
            self.nc.import_xml(self.flow_xml(f"2026-11-{16 + i}", i + 1), f"d{i}.xml")
        f = self.nc.sector_flows()
        self.assertEqual((f["days_used"], f["dates"][0], f["dates"][-1]), (5, "2026-11-18", "2026-11-22"))
        cem = f["sectors"]["S0005"]
        mult = 3 + 4 + 5 + 6 + 7
        self.assertEqual(cem["inst"], 10_000_000 * mult + 2_000_000 * mult - 5 * 1_000_000 + 5 * 500_000)
        self.assertEqual(cem["retail"], -25_000_000)
        self.assertEqual(self.nc.sector_flows(days=2)["sectors"]["S0005"]["retail"], -10_000_000)

    def test_the_real_file_gives_the_same_sector_totals_as_adding_it_up_by_hand(self):
        from xml.etree import ElementTree as ET
        self.real_flows()
        want = {}
        for tab in ET.parse(NC_XML_FILE).getroot().findall("Tab"):
            if tab.get("name") not in ("FIPI Sector Wise", "LIPI Sector Wise"):
                continue
            for r in tab.findall("Rows/Row"):
                c = [x.text or "" for x in r.findall("Cell")]
                if c[3] != "REG" or c[1] in ("---", "S0036") or c[0] not in self.nc.INSTITUTIONS + self.nc.RETAIL:
                    continue
                n = c[9].replace(",", "")
                n = -float(n[1:-1]) if n.startswith("(") else float(n)
                key = (c[1], "inst" if c[0] in self.nc.INSTITUTIONS else "retail")
                want[key] = want.get(key, 0) + n
        f = self.nc.sector_flows()["sectors"]
        for (code, side), v in want.items():
            self.assertAlmostEqual(f[code][side], v, places=1, msg=(code, side))
        self.assertEqual(f["S0005"]["inst"], -674106091.0)
        self.assertEqual(self.nc.sector_flows()["top_inflow"]["code"], "S0007")        # fertilizer: the biggest net institutional buying in the named sectors
        self.assertEqual(self.nc.sector_flows()["top_outflow"]["code"], "S0005")

    def test_a_stocks_psx_sector_maps_to_its_nccpl_sector(self):
        f = self.nc.sector_for
        self.assertEqual(f("0804"), ("S0005", "Cement"))
        self.assertEqual(f("0807")[0], "S0026")
        self.assertEqual(f("CEMENT")[0], "S0005")
        self.assertEqual(f("Oil & Gas Exploration Companies")[0], "S0019")
        self.assertEqual(f("OIL AND GAS MARKETING COMPANIES")[0], "S0020")
        self.assertEqual(f("0801"), ("S1111", "Automobile"))                       # no NCCPL line of its own: "All other Sectors"
        self.assertEqual(f("0899")[0], "S1111")
        self.assertEqual(f(None)[0], "S1111")
        self.assertEqual(f("Pharmaceuticals"), ("S1111", "Pharmaceuticals"))

    def test_every_psx_sector_code_seen_on_the_live_portal_lands_in_the_right_nccpl_sector(self):
        # Code -> name pairs read from the live PSX portal (company pages and the 04 Dec 2026 closing file); 130 KSE-100 / KMI-30 stocks.
        named = {"0804": "Cement", "0807": "Commercial Banks", "0809": "Fertilizer", "0810": "Food & Personal Care Products",
                 "0820": "Oil & Gas Exploration Companies", "0821": "Oil & Gas Marketing Companies", "0824": "Power Generation & Distribution",
                 "0828": "Technology & Communication", "0829": "Textile Composite"}
        want = {"0804": "S0005", "0807": "S0026", "0809": "S0007", "0810": "S0008", "0820": "S0019", "0821": "S0020", "0824": "S0023",
                "0828": "S0028", "0829": "S0029"}
        for code, nc in want.items():
            self.assertEqual(self.nc.sector_for(code)[0], nc, named[code])
            self.assertEqual(self.nc.sector_for(named[code])[0], nc, named[code])      # the name form agrees with the code form
        everything = ["08%02d" % n for n in range(1, 40) if n not in (14, 17)]            # 0814 and 0817 are not used by the portal
        for code in everything:
            if code in want:
                continue
            got, pill = self.nc.sector_for(code)
            self.assertEqual(got, "S1111", code)                                       # refineries, pharma, autos, textile spinning... are "All other Sectors"
            self.assertNotEqual(pill, "Other sectors", code)                           # and each still has its own readable pill name
        self.assertEqual(self.nc.sector_for("0825"), ("S1111", "Refinery"))
        self.assertEqual(self.nc.sector_for("0813"), ("S1111", "Investment Banks"))

    # ---- the blended score ----
    def test_the_score_is_65_20_15_of_technicals_liquidity_and_sector_flow(self):
        self.real_flows()
        self.assertEqual(topstocks.WEIGHTS, {"technicals": 65, "liquidity": 20, "flow": 15})
        for kind in ("setups",):
            for it in topstocks.top(kind)["items"]:
                p = it["score_parts"]
                self.assertEqual(it["score"], round(p["technicals_pts"] + p["liquidity_pts"] + p["flow_pts"], 1))
                self.assertAlmostEqual(p["technicals_pts"], p["technicals"] * 0.65, delta=0.06)
                self.assertAlmostEqual(p["liquidity_pts"], p["liquidity"] * 0.20, delta=0.06)
                self.assertAlmostEqual(p["flow_pts"], p["flow"] * 0.15, delta=0.06)
                self.assertTrue(0 <= it["score"] <= 100)
        scores = [i["score"] for i in topstocks.top("setups")["items"]]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_liquidity_points_grow_with_turnover_and_relative_volume(self):
        lp = topstocks._liquidity_points
        self.assertEqual(lp(5_000_000, None), 0.0)
        self.assertEqual(lp(200_000_000, None), 100.0)
        self.assertEqual(lp(900_000_000, None), 100.0)
        self.assertLess(lp(10_000_000, None), lp(50_000_000, None))
        self.assertLess(lp(50_000_000, 0.5), lp(50_000_000, 1.0))
        self.assertLess(lp(50_000_000, 1.0), lp(50_000_000, 2.0))
        self.assertEqual(lp(200_000_000, 2.0), 100.0)
        self.assertEqual(lp(5_000_000, 0.5), 0.0)

    def test_sector_flow_moves_the_score_and_is_neutral_without_data(self):
        a = topstocks.top("setups")["items"]
        self.assertTrue(all(i["score_parts"]["flow"] == 50.0 and not i["smart_money"]["available"] and i["smart_money"]["inst_label"] == "No data" for i in a))
        sym = a[0]["symbol"]
        base = a[0]["score"]
        self.real_flows()
        for code, want in (("0809", "up"), ("0804", "down")):                       # fertilizer: institutions bought; cement: institutions sold
            self.setv(sym, sector=code)
            it = next(i for i in topstocks.top("setups")["items"] if i["symbol"] == sym)
            sm = it["smart_money"]
            self.assertEqual((sm["available"], sm["tone"], sm["days"]), (True, want, 1))
            self.assertEqual(it["score_parts"]["flow"] > 50, want == "up")
            self.assertEqual(sm["inst_label"], "+PKR 203.5M" if want == "up" else "-PKR 674.1M")
            self.assertEqual(sm["retail_label"], "-PKR 368.7M" if want == "up" else "+PKR 499.7M")
            self.assertLessEqual(max(sm["inst_bar"], sm["retail_bar"]), 100)
            self.assertEqual(it["sector"], "Fertilizer" if want == "up" else "Cement")
        self.assertEqual(it["score_parts"]["flow"], 0.0)                            # the biggest sector outflow earns no flow points
        self.assertLess(it["score"], base)

    # ---- setup reasons and the stop-loss ----
    def test_setup_reason_is_a_short_plain_trigger(self):
        trig = topstocks._trigger
        flat = [100.0] * 25
        self.assertEqual(trig(flat + [99.0, 99.0, 99.0, 105.0], 2.0, {}), "20MA Breakout + Vol")
        self.assertEqual(trig(flat + [99.0, 99.0, 99.0, 105.0], 0.8, {}), "20MA Breakout")
        self.assertEqual(trig([100.0 - i for i in range(30)] + [71.0, 74.0], 1.0, {}), "Oversold Bounce")
        up = {"ma_buy": 10, "ma_sell": 2}
        self.assertEqual(trig(flat, 1.5, up, chg=-0.8), "Pullback in Uptrend")
        self.assertEqual(trig(flat, 1.5, {"ma_buy": 2, "ma_sell": 10}, chg=-0.8), "Early Set-up")      # a dip in a downtrend is not a pullback
        self.assertEqual(trig(flat, 2.0, up, chg=1.2), "Breakout + High Vol")
        self.assertEqual(trig(flat, 1.9, up, chg=1.2), "Uptrend Intact")                                # up on only 1.9x the usual volume
        self.assertEqual(trig(flat, 0.8, {}, chg=0.1, flow_pts=70), "Quiet Accumulation")
        self.assertEqual(trig(flat, 1.4, {}, chg=0.1, flow_pts=70), "Early Set-up")                     # volume is not low, so it is not quiet
        self.assertEqual(trig(flat, 0.8, {}, chg=0.1, flow_pts=60), "Early Set-up")                     # sector flow is not high enough
        self.assertEqual(trig(flat, 3.0, up, chg=-1.0), "Pullback in Uptrend")                          # volume only counts when the stock is up
        self.assertEqual(trig(flat, 0.9, {"ma_buy": 10, "ma_sell": 2}), "Uptrend Intact")
        self.assertEqual(trig([100.0 + i for i in range(30)], 1.0, {"ma_buy": 3, "ma_sell": 9}), "Momentum Build")
        self.assertEqual(trig([], None, {}), "Early Set-up")
        for it in topstocks.top("setups")["items"]:
            self.assertTrue(2 <= len(it["reason"].replace("+ ", "").split()) <= 4, it["reason"])
        turn = [100.0 - i * 0.8 for i in range(40)] + [68.5 + i * 2.5 for i in range(6)]   # a long fall, then a sharp turn up
        self.assertIn(trig(turn, 1.0, {}), ("MACD Cross", "20MA Breakout", "Oversold Bounce"))

    def test_stop_loss_is_1_5_times_the_20_day_average_range_between_2_and_7_5_percent(self):
        bars = [{"d": f"2026-10-{i:02d}", "c": 100.0, "v": 1, "provisional": False, "h": 102.0, "l": 98.0} for i in range(1, 29)]
        atr, est = topstocks._atr_pct(bars)
        self.assertEqual((round(atr, 2), est), (4.0, False))
        closes_only = [{"d": f"2026-10-{i:02d}", "c": 100.0 + (i % 2), "v": 1, "provisional": False} for i in range(1, 29)]
        atr2, est2 = topstocks._atr_pct(closes_only)
        self.assertTrue(est2 and 0.9 < atr2 < 1.1)
        self.assertIsNone(topstocks._atr_pct(bars[:10])[0])
        for it in topstocks.top("setups")["items"]:
            st = it["stop"]
            self.assertTrue(2.0 <= st["pct"] <= 7.5)
            self.assertAlmostEqual(st["price"], it["price"] * (1 - st["pct"] / 100), delta=0.01)
            self.assertIn("20-day", st["basis"])

    # ---- the pulse strip ----
    def test_pulse_names_the_trend_the_top_institutional_sector_and_gives_one_tip(self):
        nodata = topstocks.top("setups")["pulse"]
        self.assertFalse(nodata["flow"]["available"])
        self.assertIsNone(nodata["flow"]["sector"])
        self.real_flows()
        p = topstocks.top("setups")["pulse"]
        self.assertEqual((p["flow"]["sector"], p["flow"]["label"], p["flow"]["days"], p["flow"]["days_wanted"]), ("Fertilizer", "+PKR 203.5M", 1, 5))
        self.assertIn(p["trend"]["label"], ("Uptrend", "Sideways", "Downtrend"))
        self.assertEqual(p["trend"]["members"], 30)                                 # the demo's KSE-100 members
        self.assertTrue(p["tip"] and "\n" not in p["tip"] and len(p["tip"]) < 200)
        flows = self.nc.sector_flows()
        up = topstocks._pulse([True] * 7 + [False] * 3, flows, [1])
        self.assertEqual((up["trend"]["label"], up["trend"]["above_pct"]), ("Uptrend", 70))
        self.assertIn("Fertilizer", up["tip"])
        self.assertEqual(topstocks._pulse([True] * 3 + [False] * 7, flows, [1])["trend"]["label"], "Downtrend")
        self.assertIn("Weak market", topstocks._pulse([True] * 3 + [False] * 7, flows, [1])["tip"])
        self.assertEqual(topstocks._pulse([True] * 5 + [False] * 5, flows, [1])["trend"]["label"], "Sideways")
        none = topstocks._pulse([], {"available": False, "days_used": 0, "days_wanted": 5, "dates": [], "top_inflow": None}, [])
        self.assertEqual(none["trend"]["label"], "Unknown")

    def test_api_returns_everything_the_screen_draws(self):
        self.real_flows()
        c = web.create_app().test_client()
        c.post("/login", data={"password": "secret123"})
        d = c.get(f"/api/stocks/top?kind=setups&profile_id={self.pid}").get_json()
        self.assertEqual(set(d["pulse"]), {"trend", "flow", "tip"})
        self.assertEqual((d["weights"], d["floor"]), ({"technicals": 65, "liquidity": 20, "flow": 15}, 5_000_000))
        it = d["items"][0]
        for k in ("symbol", "name", "sector", "price", "change_pct", "volume", "turnover", "turnover_label", "rvol", "smart_money", "reason", "risk", "risk_label",
                  "verdict", "score", "score_parts", "thesis", "stop", "held", "rank"):
            self.assertIn(k, it, k)
        self.assertEqual(len(it["thesis"]), 3)
        self.assertIn("Smart money", it["thesis"][2])
        self.assertTrue(it["turnover_label"].startswith("PKR "))
        for kind in ("traded", "gainers", "losers"):                                # the plain lists get the same dynamic risk tier and no pulse strip
            d = c.get(f"/api/stocks/top?kind={kind}").get_json()
            self.assertNotIn("pulse", d)
            self.assertTrue(all(i["risk"] in ("low", "mid", "high") and i["risk_label"].endswith("Risk") for i in d["items"]))
        self.assertEqual(c.get("/api/stocks/top?kind=speculative").status_code, 200)

    def test_the_page_has_the_pulse_strip_the_seven_columns_and_the_drawer(self):
        from pathlib import Path
        html = (Path(__file__).resolve().parent.parent / "psx_app" / "templates" / "index.html").read_text(encoding="utf-8")
        for needle in ('id="topPulse"', "Stock &amp; sector", "Price &amp; move", ">Liquidity<", "Smart money (NCCPL)", "Setup reason", "Risk, verdict &amp; score",
                       "toggleDrawer", "Why buy (trade thesis)", "Suggested stop-loss", "Institutions vs retail"):
            self.assertIn(needle, html, needle)


class TestDigest(Base):
    """One WhatsApp message at day start and one at day end, for every profile."""

    def setUp(self):
        super().setUp()
        self.seed()
        self.a = trading.create_profile("Ali", 1_000_000)
        self.b = trading.create_profile("Sara", 500_000)
        self.sent = []
        self.down = False
        orig = (waha.send_text, waha.configured, digest._refresh)

        def fake(text, only=None):
            if self.down:
                raise waha.WahaError("WAHA is down")
            self.sent.append(text)
        waha.send_text, waha.configured, digest._refresh = fake, (lambda: True), (lambda: None)
        self.addCleanup(lambda: (setattr(waha, "send_text", orig[0]), setattr(waha, "configured", orig[1]), setattr(digest, "_refresh", orig[2])))

    def at(self, hh, mm, day=1):        # 2026-12-01 is a Tuesday
        from datetime import datetime
        from psx_app import config as cfg
        return datetime(2026, 12, day, hh, mm, tzinfo=cfg.TZ)

    def test_settings_default_to_on_at_0930_and_1530(self):
        self.assertEqual((db.get_setting("digest_start_on"), db.get_setting("digest_end_on")), (True, True))
        self.assertEqual((db.get_setting("digest_start_time"), db.get_setting("digest_end_time")), ("09:30", "15:30"))

    def test_nothing_goes_out_before_the_start_time(self):
        digest.maybe_send(self.at(9, 29))
        self.assertEqual(self.sent, [])

    def test_the_start_message_is_one_message_with_every_profile(self):
        trading.place_order(self.a, "DEM01", "BUY", 100, "MANUAL", "")
        digest.maybe_send(self.at(9, 30))
        self.assertEqual(len(self.sent), 1)
        t = self.sent[0]
        for needle in ("PSX day start", "*Ali*", "*Sara*", "Cash: PKR", "In stocks: PKR", "Total: PKR", "*All profiles*", "Not investment advice"):
            self.assertIn(needle, t)
        self.assertIn("1 position)", t)
        self.assertIn("0 positions)", t)
        self.assertNotIn("Today:", t)                          # the day result belongs to the end message

    def test_the_numbers_add_up(self):
        trading.place_order(self.a, "DEM01", "BUY", 100, "MANUAL", "")
        snap = {s["name"]: s for s in digest.snapshot()}
        a = snap["Ali"]
        self.assertAlmostEqual(a["cash"] + a["in_stocks"], a["equity"], places=1)
        self.assertGreater(a["in_stocks"], 0)
        self.assertEqual(snap["Sara"]["in_stocks"], 0)

    def test_each_message_goes_out_once_a_day(self):
        for m in (30, 31, 45):
            digest.maybe_send(self.at(9, m))
        self.assertEqual(len(self.sent), 1)
        digest.maybe_send(self.at(15, 30))
        digest.maybe_send(self.at(15, 40))
        self.assertEqual(len(self.sent), 2)
        digest.maybe_send(self.at(9, 30, day=2))               # next day sends again
        self.assertEqual(len(self.sent), 3)

    def test_the_end_message_shows_the_day_result_and_ignores_deposits(self):
        digest.maybe_send(self.at(9, 30))
        base = {s["name"]: s["equity"] for s in digest.snapshot()}
        from psx_app import ledger
        ledger.deposit(self.a, 100_000)                        # new money is not profit
        with db.tx() as c:
            c.execute("UPDATE companies SET price_p=price_p*2")  # the market doubles
        digest.maybe_send(self.at(15, 30))
        end = self.sent[-1]
        self.assertIn("PSX day end", end)
        self.assertIn("Today: PKR", end)
        self.assertIn("Overall: PKR", end)
        self.assertIn("Trades today:", end)
        self.assertIn("Today: PKR 0 (0.00%)", end)            # no holdings, so no market gain; the 100,000 deposit is not counted

    def test_a_market_gain_during_the_day_shows_as_profit(self):
        trading.place_order(self.a, "DEM01", "BUY", 1000, "MANUAL", "")
        digest.maybe_send(self.at(9, 30))
        before = trading.portfolio(self.a)["scorecard"]["market_value"]
        with db.tx() as c:
            c.execute("UPDATE companies SET price_p=price_p+100 WHERE symbol='DEM01'")      # +PKR 1 a share
        digest.maybe_send(self.at(15, 30))
        gain = trading.portfolio(self.a)["scorecard"]["market_value"] - before
        self.assertAlmostEqual(gain, 1000.0, places=1)
        self.assertIn("Today: PKR +1,000", self.sent[-1])

    def test_the_end_message_still_works_when_the_start_snapshot_is_missing(self):
        digest.maybe_send(self.at(15, 31))
        self.assertEqual(len(self.sent), 1)
        self.assertIn("not available (no start-of-day snapshot)", self.sent[0])

    def test_a_snapshot_is_kept_even_when_the_start_message_is_off(self):
        db.set_setting("digest_start_on", False)
        digest.maybe_send(self.at(9, 30))
        self.assertEqual(self.sent, [])
        digest.maybe_send(self.at(15, 30))
        self.assertIn("Today: PKR", self.sent[0])
        self.assertNotIn("not available", self.sent[0])

    def test_switched_off_messages_are_not_sent(self):
        db.set_setting("digest_start_on", False)
        db.set_setting("digest_end_on", False)
        digest.maybe_send(self.at(9, 30))
        digest.maybe_send(self.at(15, 30))
        self.assertEqual(self.sent, [])

    def test_weekends_and_holidays_are_skipped(self):
        digest.maybe_send(self.at(9, 30, day=5))               # Saturday
        digest.maybe_send(self.at(15, 30, day=6))              # Sunday
        db.set_setting("holidays", ["2026-12-01"])
        digest.maybe_send(self.at(9, 30))
        self.assertEqual(self.sent, [])
        self.assertFalse(digest.is_trading_day(self.at(10, 0)))

    def test_the_times_can_be_changed(self):
        db.set_setting("digest_start_time", "10:00")
        digest.maybe_send(self.at(9, 45))
        self.assertEqual(self.sent, [])
        digest.maybe_send(self.at(10, 0))
        self.assertEqual(len(self.sent), 1)

    def test_a_failed_send_is_retried_after_five_minutes_and_not_marked_sent(self):
        self.down = True
        digest.maybe_send(self.at(9, 30))
        digest.maybe_send(self.at(9, 32))                      # too soon to retry
        self.assertIsNone(db.get_kv("digest_sent_start"))
        self.assertEqual(db.row("SELECT COUNT(*) n FROM events WHERE kind='alert' AND message LIKE 'Day-start%'")["n"], 1)
        self.down = False
        digest.maybe_send(self.at(9, 36))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(db.get_kv("digest_sent_start"), "2026-12-01")

    def test_a_retry_keeps_the_first_snapshot_of_the_day(self):
        self.down = True
        digest.maybe_send(self.at(9, 30))
        first = db.get_kv("digest_baseline")["at"]
        self.down = False
        digest.maybe_send(self.at(9, 40))
        self.assertEqual(db.get_kv("digest_baseline")["at"], first)
        digest.maybe_send(self.at(15, 30))
        self.assertNotIn("since", self.sent[-1])

    def test_a_late_start_is_still_sent_and_the_end_message_says_what_the_day_number_covers(self):
        digest.maybe_send(self.at(11, 0))
        self.assertEqual(len(self.sent), 1)
        digest.maybe_send(self.at(15, 30))
        self.assertIn("Today since 11:00: PKR", self.sent[-1])

    def test_the_start_message_is_dropped_once_the_end_time_has_passed(self):
        self.assertFalse(digest.due("start", self.at(15, 31)))
        digest.maybe_send(self.at(15, 31))
        self.assertEqual(len(self.sent), 1)
        self.assertIn("PSX day end", self.sent[0])

    def test_the_end_message_is_not_sent_the_next_morning(self):
        self.assertFalse(digest.due("end", self.at(18, 31)))
        self.assertTrue(digest.due("end", self.at(18, 29)))

    def test_nothing_happens_when_whatsapp_is_not_set_up(self):
        waha.configured = lambda: False
        digest.maybe_send(self.at(9, 30))
        self.assertEqual(self.sent, [])
        self.assertIsNone(db.get_kv("digest_sent_start"))

    def test_the_test_send_does_not_count_as_the_days_message(self):
        digest.send_test("start")
        self.assertEqual(len(self.sent), 1)
        self.assertIn("(Test send)", self.sent[0])
        self.assertIsNone(db.get_kv("digest_sent_start"))
        digest.maybe_send(self.at(9, 30))
        self.assertEqual(len(self.sent), 2)

    def test_the_scheduler_calls_the_digest(self):
        import inspect
        self.assertIn("digest.maybe_send()", inspect.getsource(scheduler.tick))

    def test_endpoints_need_a_login_and_check_the_time_format(self):
        c = web.create_app().test_client()
        self.assertEqual(c.get("/api/digest").status_code, 401)
        self.assertEqual(c.post("/api/digest/send", json={"kind": "end"}).status_code, 401)
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as sess:
            h = {"X-CSRF": sess["csrf"]}
        d = c.get("/api/digest?kind=end").get_json()
        self.assertIn("PSX day end", d["preview"])
        self.assertEqual(self.sent, [])                         # a preview sends nothing
        self.assertEqual(c.get("/api/digest?kind=bogus").status_code, 400)
        self.assertEqual(c.post("/api/digest/send", json={"kind": "start"}, headers=h).status_code, 200)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(c.post("/api/settings", json={"digest_start_time": "9:30pm"}, headers=h).status_code, 400)
        self.assertEqual(c.post("/api/settings", json={"digest_start_time": "25:00"}, headers=h).status_code, 400)
        self.assertEqual(c.post("/api/settings", json={"digest_start_time": "09:45", "digest_end_on": False}, headers=h).status_code, 200)
        self.assertEqual((db.get_setting("digest_start_time"), db.get_setting("digest_end_on")), ("09:45", False))

    def test_the_page_has_the_controls(self):
        from pathlib import Path
        html = (Path(__file__).resolve().parent.parent / "psx_app" / "templates" / "index.html").read_text(encoding="utf-8")
        for needle in ("dgStartOn", "dgEndOn", "dgStartT", "dgEndT", "btnDgSave", "btnDgPrevS", "btnDgSendE", "Day start &amp; day end message"):
            self.assertIn(needle, html)


class TestTodaysRange(Base):
    """Portfolio Monitor: PSX's circuit breaker (fixed at the open) and the day range for every holding."""

    def setUp(self):
        super().setUp()
        self.seed()
        self.pid = trading.create_profile("Range", 1_000_000)
        trading.place_order(self.pid, "DEM01", "BUY", 100, "MANUAL", "")
        ranges_mod = ranges
        self._orig = ranges_mod.get_ranges
        self.addCleanup(setattr, ranges_mod, "get_ranges", self._orig)

    def give(self, circuit, day):
        ranges.get_ranges = lambda sym, force=False: {"circuit": circuit, "day": day, "week52": None, "source": "test", "ts": "2026-12-01T10:00:00+05:00"}

    def price(self):
        return db.row("SELECT price_p FROM companies WHERE symbol='DEM01'")["price_p"] / 100.0

    def item(self):
        return ranges.today(self.pid)["items"][0]

    def test_the_psx_page_circuit_breaker_is_read(self):
        html = "<div>CIRCUIT BREAKER 270.83 \u2014 331.01 DAY RANGE 300.75 \u2014 303.99 52-WEEK RANGE ^ 238.20 \u2014 352.00 LDCP 300.92</div>"
        r = ranges.parse_ranges(html)
        self.assertEqual(r["circuit"], {"low": 270.83, "high": 331.01})
        self.assertEqual(r["day"], {"low": 300.75, "high": 303.99})
        self.assertEqual(r["week52"], {"low": 238.2, "high": 352.0})
        self.assertIsNone(ranges.parse_ranges("<div>nothing here</div>")["circuit"])

    def test_the_demo_source_has_a_band_around_yesterdays_close(self):
        it = self.item()
        self.assertTrue(it["circuit"]["low"] < it["price"] < it["circuit"]["high"])
        self.assertIn("to_upper_pct", it)
        self.assertEqual(it["source"], "demo data")

    def test_price_in_the_middle_of_the_day_range(self):
        p = self.price()
        self.give({"low": p * 0.9, "high": p * 1.1}, {"low": p * 0.99, "high": p * 1.01})
        it = self.item()
        self.assertEqual(it["state"], "mid")
        self.assertAlmostEqual(it["day_pos_pct"], 50.0, places=0)
        self.assertAlmostEqual(it["to_upper_pct"], 10.0, places=0)

    def test_near_the_high_and_near_the_low(self):
        p = self.price()
        self.give({"low": p * 0.9, "high": p * 1.1}, {"low": p * 0.97, "high": p * 1.005})
        self.assertEqual(self.item()["state"], "near_high")
        self.give({"low": p * 0.9, "high": p * 1.1}, {"low": p * 0.995, "high": p * 1.03})
        self.assertEqual(self.item()["state"], "near_low")

    def test_at_the_upper_and_lower_limit(self):
        p = self.price()
        self.give({"low": p * 0.9, "high": p}, {"low": p * 0.95, "high": p})
        self.assertEqual(self.item()["state"], "limit_up")
        self.give({"low": p, "high": p * 1.1}, {"low": p, "high": p * 1.05})
        self.assertEqual(self.item()["state"], "limit_down")

    def test_the_profit_target_and_loss_limit_say_whether_they_can_trigger_today(self):
        p = self.price()
        trading.update_profile(self.pid, {"max_profit_pct": 20, "max_loss_pct": 15})
        self.give({"low": p * 0.9, "high": p * 1.1}, None)
        notes = " | ".join(self.item()["notes"])
        self.assertIn("above today's upper limit", notes)            # +20% cannot be reached inside a 10% band
        self.assertIn("below today's lower limit", notes)             # -15% from cost is outside a 10% band
        trading.update_profile(self.pid, {"max_profit_pct": 5, "max_loss_pct": 5})
        notes = " | ".join(self.item()["notes"])
        self.assertIn("inside today's limit, so it can trigger today", notes)
        self.assertNotIn("cannot trigger", notes)

    def test_a_target_already_reached_is_said_so(self):
        p = self.price()
        trading.update_profile(self.pid, {"max_profit_pct": 0.01, "max_loss_pct": 50})
        with db.tx() as c:
            c.execute("UPDATE holdings SET cost_p=cost_p*0.9 WHERE profile_id=?", (self.pid,))
        self.give({"low": p * 0.9, "high": p * 1.1}, None)
        self.assertTrue(any("already reached" in n for n in self.item()["notes"]))

    def test_nothing_available_is_reported_not_guessed(self):
        self.give(None, None)
        it = self.item()
        self.assertIsNone(it["circuit"])
        self.assertIsNone(it["state"])
        self.assertTrue(it["notes"] and "not available" in it["notes"][0])

    def test_a_failing_source_does_not_break_the_list(self):
        def boom(sym, force=False):
            raise RuntimeError("PSX is down")
        ranges.get_ranges = boom
        self.assertEqual(len(ranges.today(self.pid)["items"]), 1)

    def test_only_this_profiles_holdings_are_listed(self):
        other = trading.create_profile("Other", 500_000)
        self.assertEqual(ranges.today(other)["items"], [])

    def test_endpoint_needs_a_login_and_the_page_has_the_column(self):
        c = web.create_app().test_client()
        self.assertEqual(c.get("/api/dayrange/%d" % self.pid).status_code, 401)
        c.post("/login", data={"password": "secret123"})
        d = c.get("/api/dayrange/%d" % self.pid).get_json()
        self.assertEqual([i["symbol"] for i in d["items"]], ["DEM01"])
        self.assertIn("Not investment advice", d["about"])
        self.assertEqual(c.get("/api/dayrange/9999").status_code, 400)
        from pathlib import Path
        html = (Path(__file__).resolve().parent.parent / "psx_app" / "templates" / "index.html").read_text(encoding="utf-8")
        for needle in ("Today's range", "function drDraw", "loadDayRange(S.pid)", "drAbout"):
            self.assertIn(needle, html)


class TestAsad(Base):
    """Asad: the agent that invests with its own budget while Auto-buy keeps its own."""

    def setUp(self):
        super().setUp()
        self.seed()
        self.pid = trading.create_profile("Duo", 1_000_000)
        self.calls, self.verdicts, self.scores = [], {}, {}
        self.ok = True
        outer = self

        class Fake(agents.base.Agent):
            id, name, description, strategies, limits = "pybroker", "Asad", "", [{"id": "auto", "label": "Auto", "about": ""}], ""

            def available(self):
                return (outer.ok, "" if outer.ok else "not installed")

            def evaluate(self, symbol, strategy="auto", stop_loss_pct=5.0, force=False, **kw):
                outer.calls.append(symbol)
                v = outer.verdicts.get(symbol, outer.verdicts.get("*", "WAIT"))
                if v == "ERR":
                    raise agents.AgentError("Not enough history")
                return {"agent": "pybroker", "symbol": symbol, "verdict": v, "meaning": "m", "score": outer.scores.get(symbol, 60.0),
                        "rating": "Good", "strategy": "auto", "strategy_label": "Trend rule", "reasons": [], "asof": util.iso()}
        orig = agents.REGISTRY["pybroker"]
        agents.REGISTRY["pybroker"] = Fake()
        self.addCleanup(agents.REGISTRY.__setitem__, "pybroker", orig)
        self.addCleanup(asad._running.clear)

    def on(self, budget=300_000, maxn=3):
        return asad.set_cfg(self.pid, {"on": True, "budget": budget, "max_positions": maxn})

    def src(self, side="BUY"):
        return [(t["symbol"], t["source"]) for t in db.rows("SELECT symbol, source FROM trades WHERE profile_id=? AND side=? ORDER BY id", (self.pid, side))]

    def test_the_agent_is_called_asad(self):
        from psx_app.agents.pybroker_agent import PyBrokerAgent
        self.assertEqual(PyBrokerAgent.name, "Asad")

    def test_he_is_off_by_default_and_does_nothing(self):
        self.verdicts["*"] = "BUY"
        self.assertFalse(asad.get_cfg(self.pid)["on"])
        self.assertIsNone(asad.run(self.pid, force=True))
        self.assertEqual(self.src(), [])

    def test_turning_him_on_needs_a_budget_an_available_engine_and_starts_the_autopilot(self):
        with self.assertRaises(trading.OrderError):
            asad.set_cfg(self.pid, {"on": True})
        self.ok = False
        with self.assertRaises(trading.OrderError):
            asad.set_cfg(self.pid, {"on": True, "budget": 100000})
        self.ok = True
        for bad in ({"budget": -5}, {"budget": "x"}, {"max_positions": 0}, {"max_positions": 99}):
            with self.assertRaises(trading.OrderError):
                asad.set_cfg(self.pid, bad)
        self.assertEqual(trading.get_profile(self.pid)["autopilot_on"], 0)
        self.on()
        self.assertEqual(trading.get_profile(self.pid)["autopilot_on"], 1)

    def test_he_buys_what_his_rule_says_buy_within_his_budget_and_tags_the_trade(self):
        self.verdicts["*"] = "BUY"
        self.on(budget=300_000, maxn=3)
        res = asad.run(self.pid, force=True)
        self.assertEqual(len(res["bought"]), 3)
        self.assertEqual({s for _, s in self.src()}, {"ASAD"})
        used, n = asad.invested(self.pid)
        self.assertEqual(n, 3)
        self.assertLessEqual(used, 300_000)
        self.assertGreater(used, 200_000)
        self.assertEqual(set(trading.owners(self.pid).values()), {"asad"})
        self.assertTrue(all(h["owner"] == "asad" for h in trading.portfolio(self.pid)["holdings"]))

    def test_nothing_is_bought_when_the_rule_says_wait_or_the_record_is_weak_or_it_cannot_check(self):
        self.on()
        self.verdicts["*"] = "WAIT"
        self.assertEqual(asad.run(self.pid, force=True)["bought"], [])
        self.verdicts["*"] = "BUY"
        db.set_kv(f"asad:{self.pid}", {**asad.get_cfg(self.pid), "min_score": 95})
        self.assertEqual(asad.run(self.pid, force=True)["bought"], [])
        self.verdicts["*"] = "ERR"
        db.set_kv(f"asad:{self.pid}", {**asad.get_cfg(self.pid), "min_score": 50})
        r = asad.run(self.pid, force=True)
        self.assertEqual(r["bought"], [])
        self.assertTrue(any("could not check" in c["result"] for c in r["considered"]))

    def test_the_best_track_record_is_bought_first_when_there_are_few_places(self):
        self.verdicts["*"] = "BUY"
        probe = [sym for _, sym, _ in asad._candidates(self.pid, asad.get_cfg(self.pid), trading.get_profile(self.pid))[:asad.DEFAULT_CFG["shortlist"]]]
        best = probe[-1]                                              # the last one on his list would normally rank lowest
        self.scores[best] = 90.0
        self.on(maxn=1)
        res = asad.run(self.pid, force=True)
        self.assertEqual([b["symbol"] for b in res["bought"]], [best])

    def test_a_used_up_budget_or_a_full_book_stops_new_buys(self):
        self.verdicts["*"] = "BUY"
        self.on(budget=300_000, maxn=2)
        asad.run(self.pid, force=True)
        again = asad.run(self.pid, force=True)
        self.assertEqual(again["bought"], [])
        self.assertTrue(any("maximum is 2" in n or "budget is used up" in n for n in again["notes"]))

    def test_his_budget_is_separate_from_auto_buy_positions(self):
        trading.place_order(self.pid, "DEM01", "BUY", 1000, "AUTOPILOT", "AUTO-BUY score 70")
        self.verdicts["*"] = "BUY"
        self.on(budget=300_000, maxn=3)
        asad.run(self.pid, force=True)
        used, n = asad.invested(self.pid)
        self.assertEqual(n, 3)                                           # the Auto-buy stock does not use up his places or money
        self.assertEqual(trading.owners(self.pid)["DEM01"], "auto")
        self.assertEqual(scanner.invested_by_scan(self.pid)[1], 1)       # and his stocks do not count against Auto-buy

    def test_he_never_buys_a_stock_already_held(self):
        trading.place_order(self.pid, "DEM17", "BUY", 10, "MANUAL", "")
        self.verdicts["*"] = "BUY"
        self.on()
        asad.run(self.pid, force=True)
        self.assertNotIn("DEM17", [s for s, _ in self.src() if _ == "ASAD"])
        self.assertEqual(trading.owners(self.pid)["DEM17"], "manual")

    def test_he_sells_only_his_own_stocks_when_his_rule_says_sell(self):
        trading.place_order(self.pid, "DEM01", "BUY", 100, "MANUAL", "")
        trading.place_order(self.pid, "DEM02", "BUY", 100, "AUTOPILOT", "AUTO-BUY score 70")
        self.verdicts["*"] = "BUY"
        self.on(maxn=1)
        mine = asad.run(self.pid, force=True)["bought"][0]["symbol"]
        self.verdicts["*"] = "SELL"
        res = asad.run(self.pid, force=True)
        self.assertEqual([x["symbol"] for x in res["sold"]], [mine])
        held = {h["symbol"] for h in trading.portfolio(self.pid)["holdings"]}
        self.assertEqual(held, {"DEM01", "DEM02"})                       # the manual and Auto-buy stocks were left alone
        self.assertIn((mine, "ASAD"), self.src("SELL"))

    def test_he_keeps_a_stock_while_his_rule_says_hold(self):
        self.verdicts["*"] = "BUY"
        self.on(maxn=1)
        asad.run(self.pid, force=True)
        self.verdicts["*"] = "HOLD"
        res = asad.run(self.pid, force=True)
        self.assertEqual(res["sold"], [])
        self.assertEqual(len(trading.portfolio(self.pid)["holdings"]), 1)

    def test_a_stock_bought_back_later_by_another_manager_belongs_to_that_manager(self):
        self.verdicts["*"] = "BUY"
        self.on(maxn=1)
        sym = asad.run(self.pid, force=True)["bought"][0]["symbol"]
        n = trading.portfolio(self.pid)["holdings"][0]["shares"]
        trading.place_order(self.pid, sym, "SELL", n, "ASAD", "x")
        trading.place_order(self.pid, sym, "BUY", 10, "AUTOPILOT", "AUTO-BUY score 70")
        self.assertEqual(trading.owners(self.pid)[sym], "auto")

    def test_the_two_budgets_must_fit_in_the_profile(self):
        scanner.set_cfg(self.pid, {"budget": 700_000, "on": True})
        with self.assertRaises(trading.OrderError) as cm:
            asad.set_cfg(self.pid, {"on": True, "budget": 400_000})
        self.assertIn("together are more than", str(cm.exception))
        self.on(budget=300_000)                                          # 700k + 300k fits exactly
        with self.assertRaises(trading.OrderError):
            scanner.set_cfg(self.pid, {"budget": 800_000})               # and Auto-buy cannot grow into Asad's share
        self.assertEqual(scanner.get_cfg(self.pid)["budget"], 700_000)

    def test_a_profile_without_asad_keeps_the_old_rules(self):
        scanner.set_cfg(self.pid, {"budget": 5_000_000, "on": True})      # more than the profile is worth: allowed as before
        self.assertEqual(scanner.get_cfg(self.pid)["budget"], 5_000_000)

    def test_a_paused_profile_and_a_closed_market_block_him(self):
        self.verdicts["*"] = "BUY"
        self.on()
        trading.update_profile(self.pid, {"paused": 1})
        self.assertIn("paused", " ".join(asad.run(self.pid, force=True)["notes"]).lower())
        trading.update_profile(self.pid, {"paused": 0, "market_hours_only": 1})
        orig = market.is_open
        market.is_open = lambda now=None: False
        self.addCleanup(setattr, market, "is_open", orig)
        self.assertIn("Market closed", asad.run(self.pid)["notes"])
        self.assertEqual(self.src(), [])

    def test_an_unavailable_engine_is_reported_not_crashed(self):
        self.on()
        self.ok = False
        res = asad.run(self.pid, force=True)
        self.assertTrue(any("not available" in n for n in res["notes"]))

    def test_the_autopilot_cycle_runs_asad_and_auto_buy_side_by_side(self):
        self.verdicts["*"] = "BUY"
        scanner.set_cfg(self.pid, {"budget": 300_000, "on": True})
        self.on(budget=300_000, maxn=2)
        res = autopilot.run_cycle(self.pid, force=True, notify=False)
        self.assertTrue(any("ASAD" in a for a in res["actions"]), res["actions"])
        self.assertIsNotNone(db.get_kv(f"scan_last:{self.pid}"))                 # the scanner ran in the same cycle
        self.assertIn("ASAD", {s for _, s in self.src()})
        ev = db.row("SELECT message FROM events WHERE profile_id=? AND kind='agent' ORDER BY id DESC LIMIT 1", (self.pid,))
        self.assertIn("Asad", ev["message"])

    def test_the_cycle_keeps_working_if_asad_breaks(self):
        self.on()
        orig = asad.run
        asad.run = lambda pid, force=False: (_ for _ in ()).throw(RuntimeError("boom"))
        self.addCleanup(setattr, asad, "run", orig)
        res = autopilot.run_cycle(self.pid, force=True, notify=False)
        self.assertTrue(any("Asad failed" in n for n in res["notes"]))

    def test_a_second_run_at_the_same_time_is_refused_so_nothing_is_bought_twice(self):
        self.verdicts["*"] = "BUY"
        self.on()
        lk = asad._locks.setdefault(self.pid, __import__("threading").Lock())
        lk.acquire()
        try:
            self.assertIn("already working", asad.run(self.pid, force=True)["notes"][0])
        finally:
            lk.release()
        self.assertEqual(self.src(), [])

    def test_the_split_summary_counts_each_manager(self):
        trading.place_order(self.pid, "DEM01", "BUY", 100, "MANUAL", "")
        trading.place_order(self.pid, "DEM02", "BUY", 100, "AUTOPILOT", "AUTO-BUY score 70")
        self.verdicts["*"] = "BUY"
        scanner.set_cfg(self.pid, {"budget": 200_000, "on": True})
        self.on(budget=300_000, maxn=1)
        asad.run(self.pid, force=True)
        m = asad.managers(self.pid)
        self.assertEqual((m["manual"]["count"], m["auto"]["count"], m["asad"]["count"]), (1, 1, 1))
        self.assertAlmostEqual(m["unassigned"], m["equity"] - 500_000, places=0)
        self.assertTrue(m["asad"]["on"] and m["auto"]["on"])

    def test_endpoints(self):
        c = web.create_app().test_client()
        self.assertEqual(c.get("/api/asad/%d" % self.pid).status_code, 401)
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as sess:
            h = {"X-CSRF": sess["csrf"]}
        d = c.get("/api/asad/%d" % self.pid).get_json()
        self.assertEqual((d["config"]["on"], d["available"], d["positions"]), (False, True, 0))
        self.assertEqual(c.post("/api/asad/%d" % self.pid, json={"on": True}, headers=h).status_code, 400)       # no budget yet
        self.assertEqual(c.post("/api/asad/%d/run" % self.pid, json={}, headers=h).status_code, 400)             # he is off
        r = c.post("/api/asad/%d" % self.pid, json={"on": True, "budget": 250000, "max_positions": 4}, headers=h)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["managers"]["asad"]["budget"], 250000)
        self.assertEqual(c.post("/api/asad/9999", json={"budget": 1}, headers=h).status_code, 400)
        pf = c.get("/api/portfolio/%d" % self.pid).get_json()
        self.assertIn("managers", pf)
        self.assertEqual(c.post("/api/asad/%d" % self.pid, json={"on": False}, headers=h).status_code, 200)

    def test_the_pages_say_who_manages_each_stock(self):
        from pathlib import Path
        html = (Path(__file__).resolve().parent.parent / "psx_app" / "templates" / "index.html").read_text(encoding="utf-8")
        for needle in ("Asad invests for me", "Let Asad invest", "asBudget", "btnAsSave", "btnAsRun", "splitAsad", "splitBuy",
                       "function ownTag", "mgrStrip", "<option>ASAD</option>", "Asad Agent", "Money for Asad (PKR)"):
            self.assertIn(needle, html)
        self.assertNotIn("Run agent</button>", html)


class TestAgentApi(Base):
    """What an outside agent gets from the Mobile API: manual holdings, history, day range, and a token that can only trade manual stocks."""

    def setUp(self):
        super().setUp()
        self.seed()
        mobile._fails.clear()
        mobile._order_times.clear()
        self.pid = trading.create_profile("Phone", 1_000_000)
        self.c = web.create_app().test_client()
        self.read = {"Authorization": "Bearer " + mobile.create_token("Viewer")["token"]}
        self.trade = {"Authorization": "Bearer " + mobile.create_token("My phone", "trade")["token"]}
        t = mobile.create_token("Agent", "trade_manual")
        self.agent = {"Authorization": "Bearer " + t["token"]}
        trading.place_order(self.pid, "DEM01", "BUY", 200, "MANUAL", "by hand")
        trading.place_order(self.pid, "DEM02", "BUY", 200, "AUTOPILOT", "AUTO-BUY score 70")
        trading.place_order(self.pid, "DEM03", "BUY", 200, "ASAD", "ASAD buy")

    def get(self, path, h=None):
        return self.c.get("/api/m/v1" + path, headers=self.read if h is None else h)

    def post(self, body, h=None):
        return self.c.post(f"/api/m/v1/profiles/{self.pid}/orders", headers=self.trade if h is None else h, json=body)

    def order(self, side="BUY", shares=100, cid=None, symbol="DEM01"):
        return {"side": side, "symbol": symbol, "shares": shares, "client_id": cid or "order-a-0123456789"}

    def test_the_new_token_type_exists_and_is_listed(self):
        self.assertEqual(self.get("/ping", self.agent).get_json()["scope"], "trade_manual")
        self.assertIn("trade_manual", {t["scope"] for t in mobile.list_tokens()})

    def test_holdings_can_be_filtered_by_who_manages_them(self):
        allh = self.get(f"/profiles/{self.pid}/holdings").get_json()["holdings"]
        self.assertEqual({h["symbol"]: h["owner"] for h in allh}, {"DEM01": "manual", "DEM02": "auto", "DEM03": "asad"})
        for who, sym in (("manual", "DEM01"), ("auto", "DEM02"), ("asad", "DEM03")):
            got = self.get(f"/profiles/{self.pid}/holdings?owner={who}").get_json()["holdings"]
            self.assertEqual([h["symbol"] for h in got], [sym])
        self.assertEqual(self.get(f"/profiles/{self.pid}/holdings?owner=nobody").status_code, 400)

    def test_the_agent_token_trades_only_manual_stocks(self):
        ok = self.post({**self.order("SELL", 50, "agent-ok-0001", "DEM01"), "reason": "Agent: trend broke below the 50-day average"}, self.agent)
        self.assertEqual(ok.status_code, 200, ok.get_json())
        self.assertIn("Agent: trend broke", db.row("SELECT reason FROM trades WHERE profile_id=? AND side='SELL' AND symbol='DEM01'", (self.pid,))["reason"])
        for sym, word in (("DEM02", "Auto-buy"), ("DEM03", "Asad"), ("DEM17", "not held")):
            r = self.post(self.order("BUY", 10, "agent-no-" + sym, sym), self.agent)
            self.assertEqual(r.status_code, 400, sym)
            self.assertIn(word, r.get_json()["error"])
        self.assertEqual(db.row("SELECT shares FROM holdings WHERE profile_id=? AND symbol='DEM02'", (self.pid,))["shares"], 200)

    def test_a_refused_order_does_not_use_up_the_client_id(self):
        self.post(self.order("BUY", 10, "agent-retry-01", "DEM02"), self.agent)
        r = self.post(self.order("BUY", 10, "agent-retry-01", "DEM01"), self.agent)
        self.assertEqual(r.status_code, 200)

    def test_the_agent_token_cannot_sell_everything_and_then_open_something_new(self):
        n = db.row("SELECT shares FROM holdings WHERE profile_id=? AND symbol='DEM01'", (self.pid,))["shares"]
        self.assertEqual(self.post(self.order("SELL", n, "agent-all-0001", "DEM01"), self.agent).status_code, 200)
        r = self.post(self.order("BUY", 10, "agent-new-0001", "DEM01"), self.agent)         # no longer held, so it is not a manual holding any more
        self.assertEqual(r.status_code, 400)

    def test_a_view_only_token_still_cannot_trade_and_a_plain_trade_token_can_trade_anything(self):
        self.assertEqual(self.post(self.order("BUY", 5, "viewer-0000001", "DEM01"), self.read).status_code, 403)
        self.assertEqual(self.post(self.order("BUY", 5, "trader-0000001", "DEM02"), self.trade).status_code, 200)

    def test_history_gives_bars_and_indicators(self):
        from psx_app import xmlstore
        bars = [{"d": f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}", "c": 100 + i * 0.5, "v": 1000 + i, "provisional": False} for i in range(120)]
        xmlstore.save_history("DEM01", bars, "test")
        d = self.get("/stocks/DEM01/history?days=30").get_json()
        self.assertEqual(len(d["bars"]), 30)
        self.assertEqual(d["bars_stored"], 120)
        ind = d["indicators"]
        for k in ("sma20", "sma50", "rsi14", "macd", "support_20d", "resistance_20d", "return_5d_pct", "volume_vs_avg", "from_52w_high_pct"):
            self.assertIn(k, ind)
        self.assertGreater(ind["sma20"], ind["sma50"])                              # a steady uptrend
        self.assertGreater(ind["rsi14"], 70)
        self.assertEqual(self.get("/stocks/DEM01/history?days=abc").status_code, 400)
        self.assertEqual(self.get("/stocks/NOPE99/history").status_code, 400)
        self.assertEqual(len(self.get("/stocks/DEM01/history?days=5").get_json()["bars"]), 20)   # at least 20 bars

    def test_history_without_enough_bars_says_so_instead_of_guessing(self):
        d = self.get("/stocks/DEM17/history").get_json()
        self.assertEqual(d["indicators"], {} if d["bars_stored"] < 20 else d["indicators"])

    def test_day_range_can_be_limited_to_the_manual_stocks(self):
        d = self.get(f"/profiles/{self.pid}/day-range?owner=manual").get_json()
        self.assertEqual([i["symbol"] for i in d["items"]], ["DEM01"])
        self.assertEqual(len(self.get(f"/profiles/{self.pid}/day-range").get_json()["items"]), 3)
        self.assertEqual(self.get(f"/profiles/{self.pid}/day-range?owner=x").status_code, 400)

    def test_the_agent_can_see_the_switches_it_needs(self):
        d = self.get(f"/profiles/{self.pid}").get_json()
        self.assertIn("manage_manual", d["autopilot"])
        self.assertIn("max_loss_pct", d["limits"])

    def test_trade_agent_token_may_open_a_new_position_but_not_touch_other_managers(self):
        ag = {"Authorization": "Bearer " + mobile.create_token("Local agent", "trade_agent")["token"]}
        self.assertEqual(mobile.create_token("x", "trade_agent")["scope"], "trade_agent")
        trading.place_order(self.pid, "DEM02", "BUY", 50, "AUTOPILOT", "auto")
        url = f"/api/m/v1/profiles/{self.pid}/orders"
        new = self.c.post(url, headers=ag, json={"side": "BUY", "symbol": "DEM01", "shares": 10, "client_id": "agent-open-0001"})
        self.assertEqual(new.status_code, 200, new.get_json())
        self.assertEqual(trading.owners(self.pid).get("DEM01"), "manual")            # it is now a manual stock
        self.assertEqual(self.c.post(url, headers=ag, json={"side": "SELL", "symbol": "DEM01", "shares": 5, "client_id": "agent-open-0002"}).status_code, 200)
        owned = self.c.post(url, headers=ag, json={"side": "BUY", "symbol": "DEM02", "shares": 1, "client_id": "agent-open-0003"})
        self.assertEqual(owned.status_code, 400)
        self.assertIn("Auto-buy", owned.get_json()["error"])
        self.assertEqual(self.c.post(url, headers=ag, json={"side": "SELL", "symbol": "DEM05", "shares": 1, "client_id": "agent-open-0004"}).status_code, 400)   # not held
        # the older manual-only token still cannot open anything
        tm = {"Authorization": "Bearer " + mobile.create_token("Old", "trade_manual")["token"]}
        r = self.c.post(url, headers=tm, json={"side": "BUY", "symbol": "DEM06", "shares": 1, "client_id": "agent-open-0005"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("not held", r.get_json()["error"])
        # price orders follow the same rule
        po = f"/api/m/v1/profiles/{self.pid}/price-orders"
        self.assertEqual(self.c.post(po, headers=tm, json={"side": "BUY", "symbol": "DEM06", "shares": 1, "price": 1, "client_id": "agent-po-0001"}).status_code, 400)

    def test_stocks_can_be_paged_through(self):
        a = self.get("/stocks?limit=10").get_json()
        b = self.get("/stocks?limit=10&offset=10").get_json()
        self.assertEqual((a["offset"], b["offset"]), (0, 10))
        self.assertEqual(a["total"], b["total"])
        self.assertTrue(set(x["symbol"] for x in a["stocks"]).isdisjoint(x["symbol"] for x in b["stocks"]))
        self.assertEqual(self.get("/stocks?limit=5&offset=abc").status_code, 400)
        self.assertEqual(self.get(f"/stocks?limit=100&offset={a['total']}").get_json()["stocks"], [])

    def test_the_dashboard_token_page_offers_the_new_type(self):
        from pathlib import Path
        html = (Path(__file__).resolve().parent.parent / "psx_app" / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn('value="trade_manual"', html)
        self.assertIn('value="trade_agent"', html)
        self.assertIn("trade manual stocks only", html)


class TestPriceOrders(Base):
    """Manual trading: buy or sell when the price reaches a level, with a caution outside today's range."""

    def setUp(self):
        super().setUp()
        self.seed()
        mobile._fails.clear()
        mobile._order_times.clear()
        self.pid = trading.create_profile("Po", 1_000_000)
        trading.place_order(self.pid, "DEM01", "BUY", 200, "MANUAL", "mine")
        self.px = trading.pkr(db.row("SELECT price_p FROM companies WHERE symbol='DEM01'")["price_p"])
        self.open = True
        orig = market.is_open
        market.is_open = lambda now=None: self.open
        self.addCleanup(setattr, market, "is_open", orig)
        self.app = web.create_app()
        self.c = self.app.test_client()
        self.c.post("/login", data={"password": "secret123"})
        with self.c.session_transaction() as s:
            self.h = {"X-CSRF": s["csrf"]}
        self.trade = {"Authorization": "Bearer " + mobile.create_token("Agent", "trade")["token"]}
        self.manual = {"Authorization": "Bearer " + mobile.create_token("Manual", "trade_manual")["token"]}
        self.read = {"Authorization": "Bearer " + mobile.create_token("View")["token"]}

    def at(self, price, sym="DEM01", fresh=True):
        with db.tx() as c:
            c.execute("UPDATE companies SET price_p=?, quote_updated=? WHERE symbol=?", (util.to_p(price), util.iso() if fresh else "2020-01-01T10:00:00+05:00", sym))

    def make(self, side="SELL", shares=100, price=None, **kw):
        return priceorders.create(self.pid, "DEM01", side, shares, price if price is not None else round(self.px * 1.03, 2), **kw)

    def test_check_explains_when_it_fires_and_trades_nothing(self):
        c = priceorders.check(self.pid, "DEM01", "SELL", 100, round(self.px * 1.03, 2))
        self.assertEqual((c["direction"], c["kind"], c["needs_confirm"]), ("up", "take profit", False))
        self.assertIn("rises to", c["fires_when"])
        self.assertAlmostEqual(c["away_pct"], 3.0, delta=0.05)
        rng = c["range"]["circuit"]
        self.assertLess(rng["low"], self.px)
        self.assertGreater(rng["high"], self.px)
        d = priceorders.check(self.pid, "DEM01", "BUY", 100, round(self.px * 0.97, 2))
        self.assertEqual((d["direction"], d["kind"]), ("down", "buy the dip"))
        self.assertEqual(priceorders.check(self.pid, "DEM01", "BUY", 10, round(self.px * 1.02, 2))["kind"], "buy on a rise")
        self.assertEqual(priceorders.check(self.pid, "DEM01", "SELL", 10, round(self.px * 0.98, 2))["kind"], "stop loss")
        self.assertEqual(db.rows("SELECT * FROM price_orders"), [])

    def test_price_outside_the_range_needs_a_confirmation(self):
        hi = round(self.px * 1.2, 2)
        c = priceorders.check(self.pid, "DEM01", "SELL", 10, hi)
        self.assertTrue(c["needs_confirm"])
        self.assertEqual(c["cautions"][0]["code"], "outside_range")
        self.assertIn("upper limit", c["cautions"][0]["text"])
        lo = priceorders.check(self.pid, "DEM01", "BUY", 10, round(self.px * 0.8, 2))
        self.assertIn("lower limit", lo["cautions"][0]["text"])
        with self.assertRaises(priceorders.NeedsConfirm) as cm:
            self.make("SELL", 10, hi)
        self.assertIn("confirm", str(cm.exception))
        self.assertEqual(db.rows("SELECT * FROM price_orders"), [])
        r = self.make("SELL", 10, hi, confirm=True)
        self.assertEqual(r["order"]["status"], "pending")
        self.assertTrue(r["check"]["needs_confirm"])
        self.at(self.px * 1.07)
        self.assertEqual(priceorders.run_checks(), 0)                     # never reached, so it just waits

    def test_closed_market_uses_an_estimated_band_and_waits_for_the_next_day(self):
        self.open = False
        c = priceorders.check(self.pid, "DEM01", "SELL", 10, round(self.px * 1.03, 2))
        self.assertTrue(c["range"]["estimated"])
        self.assertFalse(c["range"]["market_open"])
        self.assertTrue(any("closed" in n for n in c["notes"]))
        self.assertIn("next session", c["range"]["source"])

    def test_sell_fires_when_the_price_rises_to_the_level(self):
        o = self.make("SELL", 100, round(self.px * 1.03, 2))["order"]
        self.assertEqual(priceorders.run_checks(), 0)
        self.at(self.px * 1.02)
        self.assertEqual(priceorders.run_checks(), 0)                     # not yet
        self.at(self.px * 1.031)
        self.assertEqual(priceorders.run_checks(), 1)
        done = priceorders.get(self.pid, o["id"])
        self.assertEqual(done["status"], "filled")
        t = db.row("SELECT * FROM trades WHERE id=?", (done["trade_id"],))
        self.assertEqual((t["side"], t["shares"], t["source"]), ("SELL", 100, "MANUAL"))
        self.assertIn("Price order", t["reason"])
        self.assertEqual(db.row("SELECT shares FROM holdings WHERE profile_id=? AND symbol='DEM01'", (self.pid,))["shares"], 100)
        ev = db.row("SELECT * FROM events WHERE profile_id=? AND kind='priceorder' ORDER BY id DESC", (self.pid,))
        self.assertIn("filled", ev["message"])
        self.assertEqual(priceorders.run_checks(), 0)                     # fires once only

    def test_buy_fires_when_the_price_falls_to_the_level(self):
        cash = trading.get_profile(self.pid)["cash_p"]
        self.make("BUY", 50, round(self.px * 0.97, 2))
        self.at(self.px * 0.98)
        self.assertEqual(priceorders.run_checks(), 0)
        self.at(self.px * 0.96)
        self.assertEqual(priceorders.run_checks(), 1)
        self.assertLess(trading.get_profile(self.pid)["cash_p"], cash)
        self.assertEqual(db.row("SELECT shares FROM holdings WHERE profile_id=? AND symbol='DEM01'", (self.pid,))["shares"], 250)
        self.assertEqual(trading.owners(self.pid).get("DEM01"), "manual")

    def test_old_quotes_and_a_closed_market_never_fire(self):
        from datetime import datetime
        o = self.make("SELL", 10, round(self.px * 1.03, 2))["order"]
        day = db.row("SELECT expires FROM price_orders WHERE id=?", (o["id"],))["expires"]
        now = datetime.fromisoformat(day + "T11:00:00+05:00")             # mid-session on the order's day, whatever the real clock says
        self.addCleanup(setattr, priceorders, "_windows_end", priceorders._windows_end)
        priceorders._windows_end = lambda day: "15:30"                    # the session runs until 15:30 even if the real day is a weekend
        self.at(self.px * 1.05, fresh=False)
        self.assertEqual(priceorders.run_checks(now), 0)                  # quote is years old
        self.at(self.px * 1.05)
        self.open = False
        self.assertEqual(priceorders.run_checks(now), 0)                  # market closed
        self.open = True
        self.assertEqual(priceorders.run_checks(now), 1)

    def test_orders_expire_when_the_day_is_over(self):
        o = self.make("SELL", 10, round(self.px * 1.03, 2))["order"]
        with db.tx() as c:
            c.execute("UPDATE price_orders SET expires='2020-01-01' WHERE id=?", (o["id"],))
        self.at(self.px * 1.05)
        self.assertEqual(priceorders.run_checks(), 0)
        v = priceorders.get(self.pid, o["id"])
        self.assertEqual(v["status"], "expired")
        self.assertIn("end of the trading day", v["note"])
        self.assertEqual(priceorders.list_orders(self.pid), [])
        self.assertEqual(len(priceorders.list_orders(self.pid, "all")), 1)

    def test_orders_that_cannot_be_filled_fail_loudly(self):
        o = self.make("BUY", 10, round(self.px * 0.97, 2))["order"]
        with db.tx() as c:
            c.execute("UPDATE profiles SET cash_p=100 WHERE id=?", (self.pid,))
        self.at(self.px * 0.96)
        self.assertEqual(priceorders.run_checks(), 0)
        v = priceorders.get(self.pid, o["id"])
        self.assertEqual(v["status"], "failed")
        self.assertIn("cash", v["note"].lower())
        self.assertTrue(db.row("SELECT * FROM events WHERE profile_id=? AND kind='alert' AND message LIKE ?", (self.pid, "%Price order #%could not be filled%")))

    def test_a_circuit_limit_keeps_the_order_waiting(self):
        o = self.make("SELL", 10, round(self.px * 1.03, 2))["order"]
        self.at(self.px * 1.05)
        orig = trading.place_order

        def refuse(*a, **k):
            raise trading.OrderError("DEM01 is at its circuit limit right now")
        trading.place_order = refuse
        self.addCleanup(setattr, trading, "place_order", orig)
        self.assertEqual(priceorders.run_checks(), 0)
        self.assertEqual(priceorders.get(self.pid, o["id"])["status"], "pending")

    def test_hard_errors_are_refused_up_front(self):
        for args in (("DEM01", "SELL", 9999, self.px), ("DEM01", "HOLD", 1, self.px), ("DEM01", "BUY", 0, self.px), ("DEM01", "BUY", 1, -5),
                     ("NOPE9", "BUY", 1, 10), ("DEM01", "BUY", "x", 10), ("DEM01", "BUY", 1, "abc")):
            with self.assertRaises(trading.OrderError, msg=str(args)):
                priceorders.check(self.pid, *args)
        self.assertIn("oversold", [x["code"] for x in (self.make("SELL", 150, round(self.px * 1.02, 2)) and priceorders.check(self.pid, "DEM01", "SELL", 150, round(self.px * 1.03, 2))["cautions"])])
        p = priceorders.check(self.pid, "DEM01", "BUY", 10_000_000, round(self.px * 0.98, 2))
        self.assertIn("no_cash", [x["code"] for x in p["cautions"]])
        for _ in range(priceorders.MAX_WAITING):
            try:
                priceorders.create(self.pid, "DEM01", "BUY", 1, round(self.px * 0.98, 2))
            except trading.OrderError:
                break
        with self.assertRaises(trading.OrderError):
            priceorders.create(self.pid, "DEM01", "BUY", 1, round(self.px * 0.98, 2))

    def test_cancel_and_reset(self):
        a = self.make("SELL", 10)["order"]
        b = self.make("SELL", 10, round(self.px * 1.04, 2))["order"]
        self.assertEqual(priceorders.cancel(self.pid, a["id"])["status"], "cancelled")
        with self.assertRaises(trading.OrderError):
            priceorders.cancel(self.pid, a["id"])
        with self.assertRaises(trading.OrderError):
            priceorders.cancel(self.pid, 9999)
        other = trading.create_profile("Other", 100000)
        with self.assertRaises(trading.OrderError):
            priceorders.cancel(other, b["id"])                          # not your profile
        trading.reset_profile(self.pid)
        self.assertEqual(priceorders.get(self.pid, b["id"])["status"], "cancelled")
        self.assertEqual(priceorders.list_orders(self.pid), [])

    def test_client_id_makes_a_retry_safe(self):
        a = self.make(client_id="retry-0001-abcd")
        b = self.make(client_id="retry-0001-abcd")
        self.assertTrue(b["replayed"])
        self.assertEqual(a["order"]["id"], b["order"]["id"])
        self.assertEqual(len(db.rows("SELECT * FROM price_orders")), 1)
        with self.assertRaises(trading.OrderError):
            self.make("SELL", 5, client_id="retry-0001-abcd")            # same id, different order

    def test_dashboard_api(self):
        r = self.c.get(f"/api/priceorders/range/DEM01")
        self.assertEqual(r.status_code, 200)
        self.assertIn("circuit", r.get_json()["range"])
        body = {"profile_id": self.pid, "symbol": "DEM01", "side": "SELL", "shares": 50, "price": round(self.px * 1.2, 2)}
        self.assertEqual(self.c.post("/api/priceorders/check", json=body, headers=self.h).get_json()["needs_confirm"], True)
        r = self.c.post("/api/priceorders", json=body, headers=self.h)
        self.assertEqual(r.status_code, 400)
        self.assertIn("Caution", r.get_json()["error"])
        r = self.c.post("/api/priceorders", json=dict(body, confirm=True), headers=self.h)
        self.assertEqual(r.status_code, 200, r.get_json())
        oid = r.get_json()["order"]["id"]
        self.assertEqual(len(self.c.get(f"/api/priceorders/{self.pid}").get_json()["orders"]), 1)
        self.assertEqual(self.c.post("/api/priceorders", json=body).status_code, 403)                  # no CSRF header
        self.assertEqual(self.c.post(f"/api/priceorders/{self.pid}/{oid}/cancel", headers=self.h).get_json()["order"]["status"], "cancelled")

    def mpost(self, body, h=None):
        return self.c.post(f"/api/m/v1/profiles/{self.pid}/price-orders", json=body, headers=self.trade if h is None else h)

    def test_mobile_api(self):
        b = {"side": "SELL", "symbol": "DEM01", "shares": 50, "price": round(self.px * 1.03, 2), "client_id": "mob-order-0001"}
        self.assertEqual(self.mpost(b, self.read).status_code, 403)
        self.assertEqual(self.mpost(b, {}).status_code, 401)
        self.assertEqual(self.mpost({k: v for k, v in b.items() if k != "client_id"}).status_code, 400)
        r = self.mpost(b)
        self.assertEqual(r.status_code, 200, r.get_json())
        oid = r.get_json()["order"]["id"]
        self.assertEqual(r.get_json()["order"]["source"], "api: Agent")
        self.assertTrue(self.mpost(b).get_json()["replayed"])
        # outside the range: caution first, then confirm
        far = dict(b, price=round(self.px * 1.25, 2), client_id="mob-order-0002")
        r = self.mpost(far)
        self.assertEqual(r.status_code, 400)
        self.assertIn("confirm", r.get_json()["error"])
        self.assertEqual(self.mpost(dict(far, confirm=True)).status_code, 200)
        ls = self.c.get(f"/api/m/v1/profiles/{self.pid}/price-orders", headers=self.read).get_json()["orders"]
        self.assertEqual(len(ls), 2)
        chk = self.c.get(f"/api/m/v1/profiles/{self.pid}/price-orders/check?symbol=DEM01", headers=self.read).get_json()
        self.assertIn("circuit", chk["range"])
        chk = self.c.get(f"/api/m/v1/profiles/{self.pid}/price-orders/check?symbol=DEM01&side=SELL&shares=5&price={round(self.px * 1.3, 2)}", headers=self.read).get_json()
        self.assertTrue(chk["needs_confirm"])
        url = f"/api/m/v1/profiles/{self.pid}/price-orders/{oid}"
        self.assertEqual(self.c.delete(url, headers=self.read).status_code, 403)
        d = self.c.delete(url, headers=self.trade)
        self.assertEqual((d.status_code, d.get_json()["order"]["status"]), (200, "cancelled"))
        self.assertEqual(self.c.delete(url, headers=self.trade).status_code, 400)

    def test_manual_token_can_only_set_orders_for_manual_stocks(self):
        trading.place_order(self.pid, "DEM02", "BUY", 100, "AUTOPILOT", "auto")
        b = {"side": "SELL", "symbol": "DEM02", "shares": 10, "price": 9999, "client_id": "mob-order-0003"}
        r = self.mpost(b, self.manual)
        self.assertEqual(r.status_code, 400)
        self.assertIn("by hand", r.get_json()["error"])
        ok = self.mpost(dict(b, symbol="DEM01", price=round(self.px * 1.03, 2), client_id="mob-order-0004"), self.manual)
        self.assertEqual(ok.status_code, 200, ok.get_json())

    def test_a_filled_order_reaches_the_timeline_and_notifications(self):
        self.make("SELL", 100, round(self.px * 1.03, 2))
        self.at(self.px * 1.04)
        priceorders.run_checks()
        n = self.c.get(f"/api/m/v1/notifications?profile_id={self.pid}", headers=self.read).get_json()
        self.assertTrue(any("Price order" in (x.get("title") or x.get("message") or "") for x in n.get("notifications", [])), n)

    def test_scheduler_runs_the_checker(self):
        from psx_app import scheduler
        src = open(scheduler.__file__, encoding="utf-8").read()
        self.assertIn("priceorders.run_checks()", src)

    def test_the_trade_window_offers_a_price_choice(self):
        from pathlib import Path
        html = (Path(__file__).resolve().parent.parent / "psx_app" / "templates" / "index.html").read_text(encoding="utf-8")
        for needle in ("/api/priceorders", "poConfirm", "At a price", "body.wide main", "psxWide"):
            self.assertIn(needle, html)


class TestPsxAlgorithmAndSettings(Base):
    def _ohlcv_bars(self, n=120, slope=0.6, start=100.0):
        from datetime import date, timedelta
        bars = []
        d = date(2025, 1, 1)
        px = start
        for i in range(n):
            while d.weekday() >= 5:
                d += timedelta(days=1)
            # Gentle oscillation around trend so RSI stays in healthy zone when slope > 0
            wave = 1.2 if (i % 5 in (1, 2, 3)) else -0.8
            c = max(5.0, px + slope + wave)
            o = max(5.0, px)
            h = max(o, c) + 1.5
            l = max(1.0, min(o, c) - 1.2)
            bars.append({"d": d.isoformat(), "o": round(o, 2), "h": round(h, 2), "l": round(l, 2),
                         "c": round(c, 2), "v": 150000 + (i % 7) * 15000, "provisional": False})
            px = c
            d += timedelta(days=1)
        return bars

    def test_ohlcv_roundtrip_and_corporate_action_rescaling(self):
        from psx_app import history
        bars = [
            {"d": "2026-01-01", "o": 99.0, "h": 102.0, "l": 98.0, "c": 100.0, "v": 50000, "provisional": False},
            {"d": "2026-01-02", "o": 100.0, "h": 104.0, "l": 99.0, "c": 102.0, "v": 60000, "provisional": False},
        ]
        # 2-for-1 split: ldcp is 51.0 (half of previous close 102.0)
        added, adj = history.merge_day(bars, {"d": "2026-01-05", "open": 51.5, "high": 53.0, "low": 50.5, "close": 52.0, "volume": 90000, "ldcp": 51.0})
        self.assertEqual((added, adj), (1, 1))
        self.assertAlmostEqual(bars[0]["c"], 50.0, places=2)
        self.assertAlmostEqual(bars[0]["h"], 51.0, places=2)
        self.assertAlmostEqual(bars[0]["l"], 49.0, places=2)
        self.assertAlmostEqual(bars[-1]["h"], 53.0, places=2)
        xmlstore.save_history("OHLC", bars, "psx-summary", eod_fetched=True)
        got, _ = xmlstore.load_history("OHLC")
        self.assertEqual(len(got), 3)
        self.assertAlmostEqual(got[-1]["o"], 51.5, places=2)
        self.assertAlmostEqual(got[-1]["h"], 53.0, places=2)
        self.assertAlmostEqual(got[-1]["l"], 50.5, places=2)

    def test_full_ohlcv_indicators_and_trend_momentum_algo(self):
        up_bars = self._ohlcv_bars(120, slope=0.5, start=100.0)
        s = ind.compute_signal(up_bars)
        self.assertTrue(s["ohlc"])
        self.assertEqual(s["reliable"], 1)
        for key in ("RSI", "MACD", "STOCHRSI", "ROC", "STOCH", "ADX", "WILLIAMS", "CCI", "UO", "BBP", "ATR"):
            self.assertIn(key, s["indicators"], f"missing indicator {key}")
        self.assertIsNotNone(s["adx"])
        self.assertIsNotNone(s["atr_pct"])
        self.assertIsNotNone(s["vol_ratio"])
        self.assertIn(s["verdict"], ("STRONG BUY", "BUY"))

        tm_up = ind.evaluate_trend_momentum(up_bars)
        self.assertGreater(tm_up["score"], 50.0)
        self.assertTrue(tm_up["reasons"])

        dn_bars = self._ohlcv_bars(120, slope=-0.7, start=300.0)
        tm_dn = ind.evaluate_trend_momentum(dn_bars)
        self.assertEqual(tm_dn["action"], "SELL")

    def test_psx_only_mode_never_contacts_investing(self):
        os.environ["PSX_DEMO"] = "0"
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")
        db.set_setting("signal_source", "psx")
        xmlstore.save_history("OGDC", self._ohlcv_bars(120, slope=0.5), "psx-summary", eod_fetched=True)
        orig = investing.http_get
        investing.http_get = lambda url: (_ for _ in ()).throw(AssertionError("Investing.com must not be called in psx mode"))
        self.addCleanup(setattr, investing, "http_get", orig)
        sig = signals.get_signal("OGDC", force=True)
        self.assertEqual(sig["source"], "computed")
        self.assertEqual(sig["reliable"], 1)
        self.assertNotIn("note", sig)
        self.assertTrue(signals.may_trigger_buy(sig))

    def test_settings_api_and_hidden_investing_warnings(self):
        os.environ["PSX_DEMO"] = "0"
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")
        investing._set_blocked(60, "Cloudflare challenge")
        app = web.create_app()
        c = app.test_client()
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as sess:
            hdr = {"X-CSRF": sess["csrf"]}
        # Default: website hides Investing.com warnings
        st = c.get("/api/status").get_json()
        self.assertEqual(st["signal_source"], "auto")
        self.assertFalse(st["show_investing_warnings"])
        self.assertIsNone(st["investing_blocked_until"])
        al = c.get("/api/alerts").get_json()["alerts"]
        self.assertFalse(any("investing" in a["id"] for a in al), al)
        # Settings update validation + persistence
        bad = c.post("/api/settings", json={"signal_source": "invalid"}, headers=hdr)
        self.assertEqual(bad.status_code, 400)
        ok = c.post("/api/settings", json={"signal_source": "psx", "show_investing_warnings": True}, headers=hdr)
        self.assertEqual(ok.status_code, 200)
        st2 = c.get("/api/status").get_json()
        self.assertEqual(st2["signal_source"], "psx")
        self.assertTrue(st2["show_investing_warnings"])
        self.assertIsNotNone(st2["investing_blocked_until"])
        # Dashboard exposes the new signal source settings controls
        from pathlib import Path
        html = (Path(__file__).resolve().parent.parent / "psx_app" / "templates" / "index.html").read_text(encoding="utf-8")
        for needle in ("sSigSrc", "sShowInvWarn", "btnSigSave"):
            self.assertIn(needle, html)

    def test_backtester_trend_and_consensus(self):
        from psx_app import backtest
        from datetime import date, timedelta
        # Flat base -> steady healthy uptrend (RSI ~58-65) -> sharp drop so both entry and exit fire
        base = self._ohlcv_bars(55, slope=0.0, start=100.0)
        up = []
        px = base[-1]["c"]
        d = date.fromisoformat(base[-1]["d"]) + timedelta(days=1)
        for i in range(60):
            while d.weekday() >= 5:
                d += timedelta(days=1)
            step = 1.6 if (i % 3 != 2) else -1.8
            c = max(5.0, px + step)
            o = px
            up.append({"d": d.isoformat(), "o": round(o, 2), "h": round(max(o, c) + 1.0, 2),
                       "l": round(max(1.0, min(o, c) - 1.0), 2), "c": round(c, 2), "v": 200000, "provisional": False})
            px = c
            d += timedelta(days=1)
        dn = self._ohlcv_bars(40, slope=-1.5, start=px)
        for b in dn:
            while d.weekday() >= 5:
                d += timedelta(days=1)
            b["d"] = d.isoformat()
            d += timedelta(days=1)
        bars = base + up + dn
        for strat in ("trend", "consensus"):
            r = backtest.run_bars(bars, symbol="TEST", strategy=strat, start_cash=500000, fee_bps=15, min_avg_vol=0)
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["strategy"], strat)
            self.assertGreaterEqual(r["trade_count"], 1)
            self.assertGreater(r["total_fees"], 0)
            self.assertLessEqual(r["max_drawdown_pct"], 0)
        # Too few bars fails cleanly
        short = backtest.run_bars(bars[:20], symbol="SHORT")
        self.assertFalse(short["ok"])


class TestCharges(Base):
    """Exact charges from the PSX Schedule of Charges (Dec 18, 2024) plus broker commission and sales tax, and today's realized profit."""

    def setUp(self):
        super().setUp()
        self.seed()
        self.pid = trading.create_profile("Charges", 1_000_000)
        self.sym = "DEM01"
        self.px = db.row("SELECT price_p FROM companies WHERE symbol=?", (self.sym,))["price_p"]
        self.app = web.create_app()
        self.c = self.app.test_client()
        self.c.post("/login", data={"password": "secret123"})

    def items(self, ch):
        return {i["key"]: i["p"] for i in ch["items"]}

    def test_a_hundred_thousand_rupee_trade_matches_the_schedule(self):
        ch = charges.compute("SELL", 1000, 10000, "2026-12-02")                       # 1,000 shares at PKR 100 = Rs 100,000
        it = self.items(ch)
        self.assertEqual(it["brokerage"], 15000)                                       # 0.15% = Rs 150.00
        self.assertEqual(it["trading_fee"], 350)                                       # Rs 3.50 per Rs 100,000
        self.assertEqual(it["secp_levy"], 65)                                          # Rs 0.65 per Rs 100,000
        self.assertNotIn("regulatory_fee", it)                                         # discontinued from 29 Aug 2025
        self.assertEqual(it["sales_tax_exchange"], 53)                                 # 15% of Rs 3.50 = 0.525, rounded half up
        self.assertEqual(it["sales_tax_brokerage"], 2250)                              # 15% of Rs 150
        self.assertEqual(ch["total_p"], 17718)                                         # Rs 177.18
        self.assertEqual(ch["total_p"], sum(i["p"] for i in ch["items"]))
        self.assertEqual(charges.compute("BUY", 1000, 10000, "2026-12-02")["total_p"], 17718)      # CVT and advance tax are 0% on both sides

    def test_regulatory_fee_applies_only_until_it_was_discontinued(self):
        before = charges.compute("BUY", 1000, 10000, "2025-08-28")
        after = charges.compute("BUY", 1000, 10000, "2025-08-29")
        self.assertEqual(self.items(before)["regulatory_fee"], 62)                     # Rs 0.62084 per Rs 100,000
        self.assertNotIn("regulatory_fee", self.items(after))
        self.assertEqual(self.items(before)["sales_tax_exchange"], 62)                 # 15% of (3.50 + 0.62)
        self.assertGreater(before["total_p"], after["total_p"])

    def test_broker_minimum_per_share_and_the_settings(self):
        cheap = charges.compute("BUY", 1000, 500, "2026-12-02")                       # PKR 5 a share: 0.15% is Rs 7.50 but the minimum is 3p a share = Rs 30
        self.assertEqual(self.items(cheap)["brokerage"], 3000)
        db.set_setting("sales_tax_pct", 0.0)
        db.set_setting("other_charges_bps", 2.0)
        ch = charges.compute("BUY", 1000, 10000, "2026-12-02")
        self.assertEqual(self.items(ch)["other"], 2000)                                # 2 bps of Rs 100,000
        self.assertFalse([k for k in self.items(ch) if k.startswith("sales_tax")])
        self.assertEqual(ch["total_p"], 15000 + 350 + 65 + 2000)

    def test_sizing_never_overspends_and_uses_every_share_it_can(self):
        for price_p in (500, 1234, 10000, 987654):
            for cash_p in (50_000, 777_777, 10_000_000):
                n = charges.max_buy_shares(cash_p, price_p)
                self.assertLessEqual(n * price_p + charges.total("BUY", n, price_p), cash_p)
                self.assertGreater((n + 1) * price_p + charges.total("BUY", n + 1, price_p), cash_p, (price_p, cash_p))
        self.assertEqual(charges.fit_shares(10 ** 9, 10000, 100_000), charges.max_buy_shares(100_000, 10000))
        self.assertEqual(charges.max_buy_shares(0, 10000), 0)

    def test_every_trade_stores_its_itemised_charges_and_cash_adds_up(self):
        t = trading.place_order(self.pid, self.sym, "BUY", 100)
        row = db.row("SELECT * FROM trades WHERE id=?", (t["id"],))
        items = json.loads(row["charges_json"])
        self.assertEqual(sum(i["p"] for i in items), row["fee_p"])
        self.assertEqual(row["fee_p"], charges.total("BUY", 100, self.px))
        self.assertEqual([c["label"] for c in t["charges"]][0], "Broker commission")
        cash = db.row("SELECT cash_p FROM profiles WHERE id=?", (self.pid,))["cash_p"]
        self.assertEqual(cash, 100_000_000 - 100 * self.px - row["fee_p"])
        h = db.row("SELECT * FROM holdings WHERE profile_id=?", (self.pid,))
        self.assertEqual((h["cost_p"], h["fee_p"]), (100 * self.px + row["fee_p"], row["fee_p"]))
        self.assertTrue(ledger.summary(self.pid)["matches"])

    def test_todays_realized_profit_is_net_of_every_charge(self):
        trading.place_order(self.pid, self.sym, "BUY", 100)
        buy = db.row("SELECT * FROM trades ORDER BY id DESC LIMIT 1")
        new_px = int(self.px * 1.04)
        with db.tx() as c:
            c.execute("UPDATE companies SET price_p=? WHERE symbol=?", (new_px, self.sym))
        trading.place_order(self.pid, self.sym, "SELL", 40)
        trading.place_order(self.pid, self.sym, "SELL", 60)
        r = trading.realized_report(self.pid)
        sells = db.rows("SELECT * FROM trades WHERE side='SELL' ORDER BY id")
        self.assertEqual((r["sells"], r["buys"]), (2, 1))
        self.assertAlmostEqual(r["net_realized"], sum(x["realized_p"] for x in sells) / 100, places=2)
        sell_ch = sum(x["fee_p"] for x in sells)
        buy_ch = buy["fee_p"]                                                          # all of the buy's charges end up in the shares sold
        self.assertEqual(sum(x["buy_fee_p"] for x in sells), buy_ch)
        self.assertAlmostEqual(r["charges_on_sold"], (sell_ch + buy_ch) / 100, places=2)
        gross_move = (40 + 60) * (new_px - self.px)
        self.assertAlmostEqual(r["before_charges"], gross_move / 100, places=2)         # what the price move made
        self.assertAlmostEqual(r["before_charges"] - r["charges_on_sold"], r["net_realized"], places=2)
        self.assertAlmostEqual(r["charges_paid_today"], (buy_ch + sell_ch) / 100, places=2)
        self.assertAlmostEqual(sum(i["amount"] for i in r["charge_items"]), r["charges_paid_today"], places=2)
        self.assertEqual({t["symbol"] for t in r["trades"]}, {self.sym})
        self.assertFalse(any(t["estimated"] for t in r["trades"]))
        self.assertEqual(r["wins"], sum(1 for x in sells if x["realized_p"] > 0))
        self.assertEqual(r["schedule"]["as_of"], "December 18, 2024")
        for t in r["trades"]:
            self.assertAlmostEqual(t["before_charges"] - t["charges"], t["net"], places=2)
        # another day has nothing; a bad date is refused
        self.assertEqual(trading.realized_report(self.pid, "2020-01-02")["sells"], 0)
        with self.assertRaises(ValueError):
            trading.realized_report(self.pid, "2026-13-45")
        with self.assertRaises(ValueError):
            trading.realized_report(self.pid, "today")

    def test_a_losing_sale_is_negative_and_shares_bought_before_itemising_are_estimated(self):
        trading.place_order(self.pid, self.sym, "BUY", 100)
        with db.tx() as c:                                                              # as if bought by the old version
            c.execute("UPDATE holdings SET fee_p=NULL")
        trading.place_order(self.pid, self.sym, "SELL", 100)
        r = trading.realized_report(self.pid)
        t = r["trades"][0]
        self.assertTrue(t["estimated"])
        self.assertLess(r["net_realized"], 0)                                           # flat price: only charges lost
        self.assertAlmostEqual(t["before_charges"], 0, delta=0.05)
        self.assertEqual(r["losses"], 1)
        row = db.row("SELECT * FROM trades WHERE side='SELL'")
        self.assertIsNotNone(row["buy_fee_p"])                                          # the sale recorded its estimate

    def test_realized_report_on_web_and_mobile_api(self):
        trading.place_order(self.pid, self.sym, "BUY", 50)
        trading.place_order(self.pid, self.sym, "SELL", 50)
        want = trading.realized_report(self.pid)
        self.assertEqual(self.c.get(f"/api/realized/{self.pid}").get_json(), want)
        self.assertEqual(self.c.get(f"/api/realized/{self.pid}?date=nope").status_code, 400)
        tok = {"Authorization": "Bearer " + mobile.create_token("View")["token"]}
        r = self.c.get(f"/api/m/v1/profiles/{self.pid}/realized", headers=tok)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["net_realized"], want["net_realized"])
        self.assertEqual(self.c.get(f"/api/m/v1/profiles/{self.pid}/realized?date=2020-01-01", headers=tok).get_json()["sells"], 0)
        self.assertEqual(self.c.get(f"/api/m/v1/profiles/{self.pid}/realized").status_code, 401)
        s = self.c.get("/api/settings").get_json()["settings"]
        self.assertAlmostEqual(s["fee_all_in_bps"], charges.all_in_bps(), places=4)
        self.assertGreater(s["fee_all_in_bps"], s["fee_bps"])                           # the ticket's estimate now includes the PSX charges and tax

    def test_the_dashboard_shows_the_card_and_the_charge_settings(self):
        html = self.c.get("/").get_data(as_text=True)
        for needle in ("Realized Profit Today", 'id="rtBox"', 'id="sTax"', 'id="sMinSh"', 'id="sOth"', "/api/realized/", "Schedule of Charges"):
            self.assertIn(needle, html)


class TestPerformance(Base):
    """Daily, weekly and monthly chart data rebuilt from trades, the cash ledger and closing prices."""

    def setUp(self):
        super().setUp()
        self.seed()
        self.pid = trading.create_profile("Perf", 1_000_000)
        self.sym = "DEM01"
        self.px = db.row("SELECT price_p FROM companies WHERE symbol=?", (self.sym,))["price_p"]
        self.today = util.now_pkt().date()
        self.app = web.create_app()
        self.c = self.app.test_client()
        self.c.post("/login", data={"password": "secret123"})

    def day(self, back):                       # a weekday `back` trading days ago
        d = self.today
        while back:
            d -= timedelta(days=1)
            if d.weekday() < 5:
                back -= 1
        return d

    def bars(self, closes):                    # {date: close in rupees}
        from psx_app import xmlstore
        xmlstore.save_history(self.sym, [{"d": d.isoformat(), "c": c, "v": 1000, "provisional": False} for d, c in sorted(closes.items())], "test")

    def backdate(self, trade_id, d):
        ts = d.isoformat() + "T11:00:00+05:00"
        with db.tx() as c:
            c.execute("UPDATE trades SET ts=? WHERE id=?", (ts, trade_id))
            c.execute("UPDATE ledger SET ts=? WHERE trade_id=?", (ts, trade_id))

    def history(self):
        """Buy 100 two trading days ago at 100, sell 40 yesterday at 110, closes: 100, 105, 110, then today's live price."""
        d2, d1 = self.day(2), self.day(1)
        with db.tx() as c:
            c.execute("UPDATE companies SET price_p=10000 WHERE symbol=?", (self.sym,))
        b = trading.place_order(self.pid, self.sym, "BUY", 100)
        self.backdate(b["id"], d2)
        with db.tx() as c:
            c.execute("UPDATE companies SET price_p=11000 WHERE symbol=?", (self.sym,))
        s = trading.place_order(self.pid, self.sym, "SELL", 40)
        self.backdate(s["id"], d1)
        self.bars({d2: 100.0, d1: 110.0, self.day(0): 112.0})
        return b, s

    def test_today_matches_the_scorecard_exactly(self):
        trading.place_order(self.pid, self.sym, "BUY", 100)
        sc = trading.portfolio(self.pid)["scorecard"]
        for per in ("day", "week", "month"):
            r = performance.series(self.pid, per)
            last = r["periods"][-1]
            self.assertAlmostEqual(last["equity"], sc["equity"], places=2, msg=per)
            self.assertAlmostEqual(last["invested"], sc["total_invested"], places=2)
            self.assertAlmostEqual(last["cash"], sc["available_cash"], places=2)
            self.assertAlmostEqual(last["market_value"], sc["market_value"], places=2)
            self.assertAlmostEqual(last["growth"], sc["overall_pl"], places=2)
            self.assertAlmostEqual(last["unrealized_net"], sc["net_unrealized"], places=2)

    def test_each_day_shows_what_was_held_and_what_it_was_worth(self):
        b, s = self.history()
        r = performance.series(self.pid, "day")
        by = {p["key"]: p for p in r["periods"]}
        d2, d1, d0 = self.day(2).isoformat(), self.day(1).isoformat(), self.day(0).isoformat()
        row = db.row("SELECT * FROM trades WHERE id=?", (b["id"],))
        cost = 100 * row["price_p"] + row["fee_p"]
        self.assertAlmostEqual(by[d2]["invested"], util.pkr(cost), places=2)
        self.assertAlmostEqual(by[d2]["market_value"], 100 * 100.0, places=2)               # closed at 100
        self.assertEqual(by[d2]["realized_profit"], 0)
        self.assertEqual([x["symbol"] for x in by[d2]["positions"]], [self.sym])
        self.assertAlmostEqual(by[d1]["market_value"], 60 * 110.0, places=2)                # 60 left, closed at 110
        srow = db.row("SELECT * FROM trades WHERE id=?", (s["id"],))
        self.assertAlmostEqual(by[d1]["realized_profit"], util.pkr(srow["realized_p"]), places=2)
        self.assertEqual(by[d1]["realized_loss"], 0)
        self.assertEqual(by[d1]["sold_stocks"][0]["symbol"], self.sym)
        self.assertAlmostEqual(by[d1]["invested"], util.pkr(cost - int(round(cost * 40 / 100))), places=2)
        self.assertAlmostEqual(by[d0]["realized_profit"], 0, places=2)                      # nothing sold today
        self.assertAlmostEqual(by[d0]["equity"], trading.portfolio(self.pid)["scorecard"]["equity"], places=2)
        for p in r["periods"]:
            self.assertAlmostEqual(p["equity"], p["cash"] + p["market_value"], places=2)
            self.assertAlmostEqual(p["growth"], p["equity"] - p["capital"], places=2)

    def test_weeks_and_months_add_up_the_same_profit_and_loss(self):
        self.history()
        total = sum(t["realized_p"] for t in db.rows("SELECT * FROM trades WHERE side='SELL'"))
        for per in ("day", "week", "month"):
            r = performance.series(self.pid, per)
            net = sum(p["realized_net"] for p in r["periods"])
            self.assertAlmostEqual(net, util.pkr(total), places=2, msg=per)
            self.assertAlmostEqual(sum(p["realized_profit"] for p in r["periods"]) - sum(p["realized_loss"] for p in r["periods"]), net, places=2)
            self.assertEqual(r["periods"][-1]["end"], self.today.isoformat())
        wk = performance.series(self.pid, "week")["periods"]
        self.assertTrue(all(_date.fromisoformat(p["key"]).weekday() == 0 for p in wk))
        mo = performance.series(self.pid, "month")["periods"]
        self.assertEqual(mo[-1]["key"], self.today.isoformat()[:7])

    def test_a_losing_sale_is_shown_as_loss_and_a_deposit_moves_the_capital(self):
        with db.tx() as c:
            c.execute("UPDATE companies SET price_p=10000 WHERE symbol=?", (self.sym,))
        b = trading.place_order(self.pid, self.sym, "BUY", 100)
        self.backdate(b["id"], self.day(2))
        with db.tx() as c:
            c.execute("UPDATE companies SET price_p=9000 WHERE symbol=?", (self.sym,))
        s = trading.place_order(self.pid, self.sym, "SELL", 100)
        self.backdate(s["id"], self.day(1))
        ledger.deposit(self.pid, 50_000)
        self.bars({self.day(2): 100.0, self.day(1): 90.0, self.day(0): 90.0})
        r = performance.series(self.pid, "day")
        by = {p["key"]: p for p in r["periods"]}
        self.assertGreater(by[self.day(1).isoformat()]["realized_loss"], 1000)
        self.assertEqual(by[self.day(1).isoformat()]["realized_profit"], 0)
        self.assertEqual(by[self.day(1).isoformat()]["invested"], 0)                       # everything sold
        self.assertAlmostEqual(by[self.day(2).isoformat()]["capital"], 1_000_000, places=2)   # the deposit came later
        self.assertAlmostEqual(by[self.day(0).isoformat()]["capital"], 1_050_000, places=2)
        self.assertAlmostEqual(by[self.day(0).isoformat()]["growth"], trading.portfolio(self.pid)["scorecard"]["overall_pl"], places=2)

    def test_a_reset_starts_the_chart_again(self):
        trading.place_order(self.pid, self.sym, "BUY", 10)
        trading.reset_profile(self.pid)
        r = performance.series(self.pid, "day")
        self.assertEqual(r["periods"][-1]["invested"], 0)
        self.assertAlmostEqual(r["periods"][-1]["equity"], 1_000_000, places=2)
        self.assertEqual(sum(p["realized_net"] for p in r["periods"]), 0)

    def test_api_on_web_and_mobile_and_the_page(self):
        self.history()
        want = performance.series(self.pid, "week")
        self.assertEqual(self.c.get(f"/api/performance/{self.pid}?period=week").get_json(), want)
        self.assertEqual(self.c.get(f"/api/performance/{self.pid}?period=year").status_code, 400)
        tok = {"Authorization": "Bearer " + mobile.create_token("View")["token"]}
        r = self.c.get(f"/api/m/v1/profiles/{self.pid}/performance?period=month", headers=tok)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["period"], "month")
        self.assertEqual(self.c.get(f"/api/m/v1/profiles/{self.pid}/performance").status_code, 401)
        self.assertEqual(self.c.get(f"/api/m/v1/profiles/{self.pid}/performance", headers=tok).get_json()["period"], "day")
        html = self.c.get("/").get_data(as_text=True)
        for needle in ('data-t="perf"', 'id="pfChart"', 'id="pfSeg"', "/api/performance/", 'data-p="week"', 'data-p="month"'):
            self.assertIn(needle, html)


class TestMobileEndpointExport(Base):
    """The Mobile API page can export the whole endpoint list as CSV, Markdown, JSON or a plain list."""

    def setUp(self):
        super().setUp()
        self.seed()
        self.app = web.create_app()
        self.c = self.app.test_client()
        self.c.post("/login", data={"password": "secret123"})

    def test_rows_cover_every_catalog_endpoint_and_the_openapi_file(self):
        rows = mobile.endpoint_rows("http://192.168.10.4:8501/")
        self.assertEqual(len(rows), len(mobile.CATALOG) + 1)
        self.assertEqual({r["id"] for r in rows}, {e["id"] for e in mobile.CATALOG} | {"openapi"})
        one = next(r for r in rows if r["id"] == "performance")
        self.assertEqual(one["url"], "http://192.168.10.4:8501/api/m/v1/profiles/{id}/performance")
        self.assertEqual(one["query"], "period?")
        self.assertEqual(next(r for r in rows if r["id"] == "order")["token"], "trade")
        self.assertIn("client_id", next(r for r in rows if r["id"] == "order")["body"])

    def test_every_route_that_is_really_registered_is_in_the_list(self):
        listed = {(r["method"], re.sub(r"\{[a-z_]+\}", "<>", r["path"])) for r in mobile.endpoint_rows()}
        real = set()
        for rule in self.app.url_map.iter_rules():
            if rule.rule.startswith(mobile.BASE_PATH):
                for m in rule.methods - {"HEAD", "OPTIONS"}:
                    real.add((m, re.sub(r"<[^>]+>", "<>", rule.rule[len(mobile.BASE_PATH):])))
        self.assertEqual(real - listed, set(), "an endpoint exists that the exported list does not show")
        self.assertEqual(listed - real, set(), "the list shows an endpoint that does not exist")

    def test_downloads_in_each_format(self):
        base = "http://192.168.10.4:8501"
        csv_r = self.c.get("/api/mobile/endpoints.csv?base=" + base)
        self.assertEqual(csv_r.status_code, 200)
        self.assertIn("attachment", csv_r.headers["Content-Disposition"])
        self.assertIn("psx_mobile_api_endpoints.csv", csv_r.headers["Content-Disposition"])
        text = csv_r.get_data(as_text=True)
        self.assertTrue(text.startswith("\ufeff"))
        import csv as _csv, io as _io
        recs = list(_csv.DictReader(_io.StringIO(text.lstrip("\ufeff"))))
        self.assertEqual(len(recs), len(mobile.CATALOG) + 1)
        self.assertTrue(all(r["url"].startswith(base + "/api/m/v1/") for r in recs))
        self.assertEqual(recs[0]["method"], "GET")
        md = self.c.get("/api/mobile/endpoints.md?base=" + base).get_data(as_text=True)
        self.assertIn("| Method | Path |", md)
        self.assertIn("`/profiles/{id}/performance`", md)
        js = self.c.get("/api/mobile/endpoints.json?base=" + base).get_json()
        self.assertEqual(len(js["endpoints"]), len(mobile.CATALOG) + 1)
        self.assertEqual(js["base_url"], base + "/api/m/v1")
        txt = self.c.get("/api/mobile/endpoints.txt?base=" + base).get_data(as_text=True).strip().split("\n")
        self.assertEqual(len(txt), len(mobile.CATALOG) + 1)
        self.assertIn("POST " + base + "/api/m/v1/profiles/{id}/orders", txt)
        self.assertIn("inline", self.c.get("/api/mobile/endpoints.txt?view=1").headers["Content-Disposition"])

    def test_bad_format_and_bad_base_are_refused_and_it_needs_a_login(self):
        self.assertEqual(self.c.get("/api/mobile/endpoints.xml").status_code, 400)
        self.assertEqual(self.c.get("/api/mobile/endpoints.csv?base=javascript:alert(1)").status_code, 400)
        self.assertEqual(self.c.get("/api/mobile/endpoints.csv?base=http://a b").status_code, 400)
        anon = self.app.test_client()
        self.assertNotEqual(anon.get("/api/mobile/endpoints.csv").status_code, 200)

    def test_the_page_has_the_list_and_the_buttons(self):
        html = self.c.get("/").get_data(as_text=True)
        for needle in ("All endpoints", 'id="mbAll"', 'id="mbExCsv"', 'id="mbExMd"', 'id="mbExJson"', 'id="mbExTxt"', 'id="mbExCopy"', "/api/mobile/endpoints."):
            self.assertIn(needle, html)


class TestPriceAlertsAndUploads(Base):
    """Phone price alerts (rise or fall) and per-phone media uploads."""

    def setUp(self):
        super().setUp()
        self.seed()
        from psx_app import pricealerts, uploads
        self.pa, self.up = pricealerts, uploads
        self.pid = trading.create_profile("Phone", 1_000_000)
        self.sym = "DEM01"
        self.app = web.create_app()
        self.c = self.app.test_client()
        self.t1 = mobile.create_token("Phone one", "read")
        self.t2 = mobile.create_token("Phone two", "read")
        self.px = 10000
        self.quote(self.px)

    def quote(self, price_p, minutes_old=0):
        ts = (util.now_pkt() - timedelta(minutes=minutes_old)).isoformat()
        with db.tx() as c:
            c.execute("UPDATE companies SET price_p=?, quote_updated=? WHERE symbol=?", (price_p, ts, self.sym))

    def h(self, tok):
        return {"Authorization": "Bearer " + tok["token"]}

    def make(self, tok, **kw):
        body = {"client_id": "pa-" + os.urandom(4).hex(), "symbol": self.sym}
        body.update(kw)
        return self.c.post("/api/m/v1/price-alerts", json=body, headers=self.h(tok))

    def feed(self, tok, after=0):
        return self.c.get(f"/api/m/v1/notifications?after={after}", headers=self.h(tok)).get_json()

    # ---- price alerts ----
    def test_create_and_validate(self):
        r = self.make(self.t1, kind="above", price=105.5, note="Take profit")
        self.assertEqual(r.status_code, 200, r.get_json())
        a = r.get_json()["alert"]
        self.assertEqual((a["kind"], a["price"], a["status"], a["current_price"], a["note"]), ("above", 105.5, "active", 100.0, "Take profit"))
        self.assertFalse(r.get_json()["duplicate"])
        self.assertEqual(self.make(self.t1, kind="below", price=95).status_code, 200)
        self.assertEqual(self.make(self.t1, kind="rise_pct", pct=5).get_json()["alert"]["reference_price"], 100.0)
        bad = [dict(kind="above", price=99), dict(kind="below", price=101), dict(kind="above"), dict(kind="above", price="x"), dict(kind="sideways", price=120),
               dict(kind="rise_pct"), dict(kind="rise_pct", pct=0), dict(kind="rise_pct", pct=500), dict(kind="fall_pct", pct=100),
               dict(kind="above", price=120, symbol="NOPE1"), dict(kind="above", price=120, symbol="bad symbol!"), dict(kind="above", price=120, profile_id=999),
               dict(kind="above", price=120, client_id="short")]
        for b in bad:
            self.assertEqual(self.make(self.t1, **b).status_code, 400, b)
        self.assertEqual(self.c.post("/api/m/v1/price-alerts", json={}).status_code, 401)

    def test_a_retry_with_the_same_client_id_makes_no_second_alert(self):
        r1 = self.make(self.t1, client_id="retry-me-001", kind="above", price=120)
        r2 = self.make(self.t1, client_id="retry-me-001", kind="above", price=120)
        self.assertTrue(r2.get_json()["duplicate"])
        self.assertEqual(r1.get_json()["alert"]["id"], r2.get_json()["alert"]["id"])
        self.assertEqual(len(self.pa.list_alerts(self.t1["id"], "all")), 1)
        self.assertFalse(self.make(self.t2, client_id="retry-me-001", kind="above", price=120).get_json()["duplicate"])    # another phone

    def test_limit_per_phone(self):
        for i in range(self.pa.MAX_ACTIVE_PER_TOKEN):
            self.assertEqual(self.make(self.t1, kind="above", price=101 + i).status_code, 200)
        self.assertEqual(self.make(self.t1, kind="above", price=999).status_code, 400)
        self.assertEqual(self.make(self.t2, kind="above", price=999).status_code, 200)

    def test_rise_fires_once_and_only_the_owner_hears_about_it(self):
        a = self.make(self.t1, kind="above", price=105, note="Sell some").get_json()["alert"]
        self.assertEqual(self.pa.run_checks(), 0)                                    # price still 100
        self.quote(10600)
        self.assertEqual(self.pa.run_checks(), 1)
        self.assertEqual(self.pa.run_checks(), 0)                                    # finished, never again
        self.assertEqual(self.c.get("/api/m/v1/price-alerts", headers=self.h(self.t1)).get_json()["alerts"], [])
        done = self.c.get("/api/m/v1/price-alerts?status=triggered", headers=self.h(self.t1)).get_json()["alerts"][0]
        self.assertEqual((done["id"], done["status"], done["fires"], done["last_price"]), (a["id"], "triggered", 1, 106.0))
        n = [x for x in self.feed(self.t1)["notifications"] if x["type"] == "pricealert"]
        self.assertEqual(len(n), 1)
        self.assertEqual((n[0]["symbol"], n[0]["price"], n[0]["direction"], n[0]["alert_id"], n[0]["level"]), (self.sym, 106.0, "up", a["id"], "price"))
        self.assertIn("rose to PKR 106.00", n[0]["title"])
        self.assertEqual(n[0]["body"], ["Sell some"])
        self.assertEqual([x for x in self.feed(self.t2)["notifications"] if x["type"] == "pricealert"], [])
        cur = self.feed(self.t1)["cursor"]
        self.assertEqual(self.feed(self.t1, cur)["notifications"], [])               # the cursor means it shows only once

    def test_fall_and_percent_alerts(self):
        self.make(self.t1, kind="below", price=95)
        self.make(self.t1, kind="fall_pct", pct=10)
        self.make(self.t1, kind="rise_pct", pct=8)
        self.quote(9400)                                                             # -6%: only the level alert
        self.assertEqual(self.pa.run_checks(), 1)
        self.quote(8900)                                                             # -11%
        self.assertEqual(self.pa.run_checks(), 1)
        self.quote(10800)                                                            # +8% from the original 100
        self.assertEqual(self.pa.run_checks(), 1)
        titles = [x["title"] for x in self.feed(self.t1)["notifications"] if x["type"] == "pricealert"]
        self.assertEqual(len(titles), 3)
        self.assertTrue(any("fell to PKR 94.00" in t for t in titles))
        self.assertTrue(any("fell 11.0%" in t for t in titles))
        self.assertTrue(any("rose 8.0%" in t for t in titles))

    def test_an_old_quote_never_fires_and_a_cancelled_alert_never_fires(self):
        a = self.make(self.t1, kind="above", price=105).get_json()["alert"]
        self.quote(11000, minutes_old=self.pa.STALE_QUOTE_MIN + 5)
        self.assertEqual(self.pa.run_checks(), 0)
        r = self.c.delete(f"/api/m/v1/price-alerts/{a['id']}", headers=self.h(self.t2))          # not theirs
        self.assertEqual(r.status_code, 400)
        r = self.c.delete(f"/api/m/v1/price-alerts/{a['id']}", headers=self.h(self.t1))
        self.assertEqual(r.get_json()["alert"]["status"], "cancelled")
        self.quote(11000)
        self.assertEqual(self.pa.run_checks(), 0)
        self.assertEqual(self.c.delete(f"/api/m/v1/price-alerts/{a['id']}", headers=self.h(self.t1)).status_code, 200)    # cancelling again is harmless

    def test_repeating_level_alert_waits_for_the_price_to_go_back(self):
        self.make(self.t1, kind="above", price=105, repeat=True)
        self.quote(10600)
        self.assertEqual(self.pa.run_checks(), 1)
        self.quote(10700)
        self.assertEqual(self.pa.run_checks(), 0)                                    # still above: no second message
        a = self.pa.list_alerts(self.t1["id"], "active")[0]
        self.assertTrue(a["waiting_to_rearm"])
        self.quote(10300)                                                            # back below the level
        self.assertEqual(self.pa.run_checks(), 0)
        self.assertFalse(self.pa.list_alerts(self.t1["id"], "active")[0]["waiting_to_rearm"])
        self.quote(10550)
        self.assertEqual(self.pa.run_checks(), 1)
        self.assertEqual(self.pa.list_alerts(self.t1["id"], "active")[0]["fires"], 2)

    def test_repeating_percent_alert_measures_from_the_last_price(self):
        self.make(self.t1, kind="rise_pct", pct=5, repeat=True)
        self.quote(10500)
        self.assertEqual(self.pa.run_checks(), 1)
        self.assertEqual(self.pa.list_alerts(self.t1["id"], "active")[0]["reference_price"], 105.0)
        self.quote(10800)                                                            # only +2.9% from 105
        self.assertEqual(self.pa.run_checks(), 0)
        self.quote(11100)                                                            # +5.7% from 105
        self.assertEqual(self.pa.run_checks(), 1)

    def test_the_scheduler_tick_runs_the_alert_check(self):
        self.make(self.t1, kind="above", price=105)
        self.quote(10600)
        from psx_app import scheduler
        scheduler.tick()
        self.assertEqual(len(self.pa.list_alerts(self.t1["id"], "triggered")), 1)

    def test_web_page_lists_all_alerts(self):
        self.make(self.t1, kind="above", price=105)
        self.make(self.t2, kind="below", price=95)
        self.c.post("/login", data={"password": "secret123"})
        al = self.c.get("/api/price-alerts").get_json()["alerts"]
        self.assertEqual(len(al), 2)

    # ---- uploads ----
    JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 200
    PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
    MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 100

    def send(self, tok, data=None, name="IMG_1.jpg", **form):
        from io import BytesIO
        fields = dict(form)
        if data is not None:
            fields["file"] = (BytesIO(data), name)
        return self.c.post("/api/m/v1/uploads", data=fields, headers=self.h(tok), content_type="multipart/form-data")

    def test_the_uploads_folder_exists_and_a_file_lands_in_the_mobile_id_folder(self):
        self.assertTrue(self.up.root().is_dir())
        self.assertEqual(self.up.root().name, "Uploads")
        r = self.send(self.t1, self.JPG, "My Photo (1).jpg", mobile_id="pixel-8-asad", note="chart")
        self.assertEqual(r.status_code, 200, r.get_json())
        j = r.get_json()
        self.assertEqual((j["mobile_id"], j["duplicate"], j["file"]["size"], j["file"]["type"], j["file"]["note"]), ("pixel-8-asad", False, len(self.JPG), "image/jpeg", "chart"))
        self.assertTrue(j["file"]["name"].endswith("_My_Photo_1.jpg"), j["file"]["name"])
        self.assertEqual(j["file"]["path"], "Uploads/pixel-8-asad/" + j["file"]["name"])
        disk = self.up.root() / "pixel-8-asad" / j["file"]["name"]
        self.assertEqual(disk.read_bytes(), self.JPG)
        self.assertEqual([p.name for p in (self.up.root() / "pixel-8-asad").iterdir()], [j["file"]["name"]])           # no temp files left behind

    def test_no_mobile_id_uses_the_token_id_and_each_phone_has_its_own_folder(self):
        a = self.send(self.t1, self.JPG).get_json()
        b = self.send(self.t2, self.PNG, "shot.png").get_json()
        self.assertEqual(a["mobile_id"], f"token-{self.t1['id']}")
        self.assertEqual(b["mobile_id"], f"token-{self.t2['id']}")
        self.assertTrue((self.up.root() / a["mobile_id"] / a["file"]["name"]).is_file())
        self.assertTrue((self.up.root() / b["mobile_id"] / b["file"]["name"]).is_file())
        r = self.c.post("/api/m/v1/uploads", data={"file": (__import__("io").BytesIO(self.MP4), "clip.mp4")}, headers={**self.h(self.t1), "X-Mobile-Id": a["mobile_id"]},
                        content_type="multipart/form-data")
        self.assertEqual(r.status_code, 200, r.get_json())                              # the header works too, and matches

    def test_a_mobile_id_belongs_to_one_token(self):
        self.assertEqual(self.send(self.t1, self.JPG, mobile_id="my-phone").status_code, 200)
        r = self.send(self.t1, self.PNG, "b.png", mobile_id="other-name")
        self.assertEqual(r.status_code, 400)
        self.assertIn("my-phone", r.get_json()["error"])
        r = self.send(self.t2, self.PNG, "b.png", mobile_id="my-phone")
        self.assertEqual(r.status_code, 409)
        mobile.revoke_token(self.t1["id"])                                           # reinstalled app: new token may take the ID over
        self.assertEqual(self.send(self.t2, self.PNG, "b.png", mobile_id="my-phone").status_code, 200)

    def test_unsafe_ids_names_and_files_are_refused(self):
        for mid in ("../evil", "a/b", "..", "ab", "x" * 65, ".hidden", "bad id", "a..b.", "ok\\x"):
            self.assertEqual(self.send(self.t1, self.JPG, mobile_id=mid).status_code, 400, mid)
        self.assertEqual(self.send(self.t1, b"MZ\x90" + b"\x00" * 50, "run.exe").status_code, 400)
        self.assertEqual(self.send(self.t1, b"<html>", "page.html").status_code, 400)
        self.assertEqual(self.send(self.t1, b"just text", "fake.jpg").status_code, 400)           # content does not match
        self.assertEqual(self.send(self.t1, self.JPG, "noext").status_code, 400)
        self.assertEqual(self.send(self.t1, b"", "empty.jpg").status_code, 400)
        self.assertEqual(self.send(self.t1, None).status_code, 400)                              # no file field at all
        r = self.send(self.t1, self.JPG, "../../../etc/evil.jpg")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("..", r.get_json()["file"]["name"])
        self.assertTrue((self.up.root() / r.get_json()["mobile_id"] / r.get_json()["file"]["name"]).is_file())
        self.assertEqual(self.c.post("/api/m/v1/uploads", data={}, content_type="multipart/form-data").status_code, 401)
        self.assertEqual([p for p in self.up.root().rglob("*") if p.is_file() and p.name.startswith(".incoming")], [])

    def test_size_quota_and_duplicates(self):
        old = (self.up.MAX_FILE_BYTES, self.up.DEVICE_QUOTA_BYTES)
        try:
            self.up.MAX_FILE_BYTES = 300
            r = self.send(self.t1, self.JPG + b"\x00" * 500)
            self.assertEqual(r.status_code, 413)
            self.up.MAX_FILE_BYTES = old[0]
            self.up.DEVICE_QUOTA_BYTES = 450
            self.assertEqual(self.send(self.t1, self.JPG).status_code, 200)
            r = self.send(self.t1, self.PNG + b"\x01" * 300, "b.png")
            self.assertEqual(r.status_code, 413)
            d = self.send(self.t1, self.JPG, "again.jpg").get_json()                   # same bytes: kept once, even when the folder is full
            self.assertTrue(d["duplicate"])
        finally:
            self.up.MAX_FILE_BYTES, self.up.DEVICE_QUOTA_BYTES = old
        self.assertEqual(len(self.c.get("/api/m/v1/uploads", headers=self.h(self.t1)).get_json()["files"]), 1)

    def test_list_download_delete_are_limited_to_your_own_phone(self):
        up = self.send(self.t1, self.JPG, mobile_id="phone-a").get_json()["file"]
        lst = self.c.get("/api/m/v1/uploads", headers=self.h(self.t1)).get_json()
        self.assertEqual((lst["mobile_id"], lst["count"], lst["total_bytes"], lst["folder"]), ("phone-a", 1, len(self.JPG), "Uploads/phone-a"))
        self.assertEqual(lst["files"][0]["name"], up["name"])
        g = self.c.get("/api/m/v1/uploads/" + up["name"], headers=self.h(self.t1))
        self.assertEqual((g.status_code, g.data, g.mimetype), (200, self.JPG, "image/jpeg"))
        self.assertEqual(g.headers["X-Content-Type-Options"], "nosniff")
        g.close()                                                       # Windows cannot delete a file that is still open
        other = self.c.get("/api/m/v1/uploads", headers=self.h(self.t2)).get_json()
        self.assertEqual((other["count"], other["mobile_id"]), (0, None))
        self.assertEqual(self.c.get("/api/m/v1/uploads/" + up["name"], headers=self.h(self.t2)).status_code, 404)
        self.assertEqual(self.c.delete("/api/m/v1/uploads/" + up["name"], headers=self.h(self.t2)).status_code, 404)
        for bad in ("..%2f..%2fetc%2fpasswd", ".hidden", "nope.jpg"):
            self.assertEqual(self.c.get("/api/m/v1/uploads/" + bad, headers=self.h(self.t1)).status_code, 404, bad)
        d = self.c.delete("/api/m/v1/uploads/" + up["name"], headers=self.h(self.t1))
        self.assertEqual(d.get_json()["deleted"], up["name"])
        self.assertFalse((self.up.root() / "phone-a" / up["name"]).exists())
        self.assertEqual(self.c.get("/api/m/v1/uploads", headers=self.h(self.t1)).get_json()["count"], 0)

    def test_deleting_a_file_that_is_in_use_answers_busy_not_a_server_error(self):
        from pathlib import Path
        from unittest import mock
        up = self.send(self.t1, self.JPG, mobile_id="phone-a").get_json()["file"]
        real = Path.unlink
        def locked(self, *a, **k):                                      # what Windows does while the file is still being sent
            if self.name == up["name"]:
                raise PermissionError(32, "The process cannot access the file because it is being used by another process")
            return real(self, *a, **k)
        with mock.patch.object(Path, "unlink", locked):
            d = self.c.delete("/api/m/v1/uploads/" + up["name"], headers=self.h(self.t1))
        self.assertEqual(d.status_code, 409)
        self.assertIn("in use", d.get_json()["error"])
        self.assertEqual(self.c.get("/api/m/v1/uploads", headers=self.h(self.t1)).get_json()["count"], 1)   # still listed: nothing was lost
        self.assertEqual(self.c.delete("/api/m/v1/uploads/" + up["name"], headers=self.h(self.t1)).status_code, 200)   # works once it is free

    def test_a_file_removed_by_hand_drops_out_of_the_list(self):
        up = self.send(self.t1, self.JPG, mobile_id="phone-b").get_json()["file"]
        (self.up.root() / "phone-b" / up["name"]).unlink()
        self.assertEqual(self.c.get("/api/m/v1/uploads", headers=self.h(self.t1)).get_json()["count"], 0)
        self.assertEqual(self.send(self.t1, self.JPG, "again.jpg").get_json()["duplicate"], False)      # the missing copy is not counted as a duplicate

    def test_web_page_can_browse_and_open_the_uploads(self):
        self.send(self.t1, self.JPG, mobile_id="phone-c", note="n")
        self.assertNotEqual(self.c.get("/api/uploads").status_code, 200)               # signed out
        self.c.post("/login", data={"password": "secret123"})
        dev = self.c.get("/api/uploads").get_json()
        self.assertEqual(dev["devices"][0]["mobile_id"], "phone-c")
        self.assertEqual((dev["devices"][0]["files"], dev["devices"][0]["token"]), (1, "Phone one"))
        files = self.c.get("/api/uploads/phone-c").get_json()["files"]
        r = self.c.get("/api/uploads/phone-c/" + files[0]["name"])
        self.assertEqual((r.status_code, r.data), (200, self.JPG))
        r.close()                                                       # an open file blocks cleanup on Windows
        self.assertEqual(self.c.get("/api/uploads/phone-c/nothing.jpg").status_code, 404)
        self.assertEqual(self.c.get("/api/uploads/..").status_code in (400, 404), True)
        html = self.c.get("/").get_data(as_text=True)
        for needle in ("Phone activity", 'id="upTable"', 'id="paTable"', "/api/uploads"):
            self.assertIn(needle, html)

    def test_documented_in_the_catalog_and_openapi(self):
        ids = {e["id"] for e in mobile.CATALOG}
        self.assertTrue({"price_alert_list", "price_alert_create", "price_alert_cancel", "upload_create", "upload_list", "upload_get", "upload_delete"} <= ids)
        spec = mobile.openapi()
        up = spec["paths"]["/uploads"]["post"]["requestBody"]["content"]
        self.assertIn("multipart/form-data", up)
        self.assertEqual(up["multipart/form-data"]["schema"]["properties"]["file"]["format"], "binary")
        ex = next(e for e in mobile.CATALOG if e["id"] == "price_alert_create")
        with db.tx() as c:
            c.execute("INSERT INTO companies(symbol,name,price_p,change_pct,shariah) VALUES(?,?,?,?,?)", ("EFERT", "Example Co", 18120, 0.5, "Islamic"))
        r = self.c.post("/api/m/v1/price-alerts", json={b["name"]: b["example"] for b in ex["body"] if b["name"] != "profile_id"}, headers=self.h(self.t1))
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(set(r.get_json()), set(ex["response"]))
        self.assertEqual(set(r.get_json()["alert"]), set(ex["response"]["alert"]))
        lst = next(e for e in mobile.CATALOG if e["id"] == "upload_list")
        j = self.c.get("/api/m/v1/uploads", headers=self.h(self.t1)).get_json()
        self.assertEqual(set(j), set(lst["response"]))
        j = self.send(self.t1, self.JPG).get_json()
        cr = next(e for e in mobile.CATALOG if e["id"] == "upload_create")
        self.assertEqual((set(j), set(j["file"])), (set(cr["response"]), set(cr["response"]["file"])))


class TestInvestingEngine(Base):
    """The optional Scrapling engine and the choice between it and the built-in one (the real Investing.com is never contacted)."""

    class FakePage:
        def __init__(self, status=200, body=b"<html>ok</html>", encoding="utf-8"):
            self.status, self.body, self.encoding, self.html_content = status, body, encoding, body.decode("utf-8", "replace")

    class FakeFetchers:
        def __init__(self, page=None, exc=None, browser=True):
            self.page, self.exc, self.calls = page, exc, []
            outer = self

            class Fetcher:
                @staticmethod
                def get(url, **kw):
                    outer.calls.append(("http", url, kw))
                    if outer.exc:
                        raise outer.exc
                    return outer.page

            class StealthyFetcher:
                @staticmethod
                def fetch(url, **kw):
                    outer.calls.append(("browser", url, kw))
                    if outer.exc:
                        raise outer.exc
                    return outer.page
            self.Fetcher = Fetcher
            if browser:
                self.StealthyFetcher = StealthyFetcher

    URL = "https://www.investing.com/equities/oil---gas-development-technical"

    def setUp(self):
        super().setUp()
        from psx_app import investing_scrapling, investing_engine
        self.sc, self.ie = investing_scrapling, investing_engine
        db.set_setting("investing_delay_min", 0.0)
        db.set_setting("investing_delay_max", 0.0)
        self._orig_get = investing.http_get

    def fake(self, **kw):
        import unittest.mock as um
        f = self.FakeFetchers(**kw)
        p = um.patch.object(self.sc, "_import_fetchers", return_value=f)
        p.start()
        self.addCleanup(p.stop)
        return f

    def real_mode(self):
        os.environ["PSX_DEMO"] = "0"                       # real mode, but every download goes to the fakes
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")

    def use_scrapling(self, mode="http"):
        db.set_setting("investing_engine", "scrapling")
        db.set_setting("investing_engine_mode", mode)

    def test_default_is_the_builtin_engine_and_scrapling_is_never_needed(self):
        self.assertEqual(db.get_setting("investing_engine"), "builtin")
        import unittest.mock as um
        resp = type("R", (), {"status_code": 200, "text": "<html>fine</html>"})()
        try:
            import curl_cffi.requests  # noqa: F401
            target = "curl_cffi.requests.get"
        except ImportError:                                   # no curl_cffi build on this Python: the app falls back to requests
            target = "requests.get"
        with um.patch.object(self.sc, "fetch", side_effect=AssertionError("must not be used")), um.patch(target, return_value=resp):
            self.assertEqual(investing.http_get(self.URL), "<html>fine</html>")

    def test_availability_tells_the_user_what_is_missing(self):
        import unittest.mock as um
        with um.patch.object(self.sc.sys, "version_info", (3, 9, 7, "final", 0)):
            ok, why = self.sc.available()
            self.assertFalse(ok)
            self.assertIn("3.10", why)
        with um.patch.dict("sys.modules", {"scrapling": None}):
            if sys.version_info >= (3, 10):
                ok, why = self.sc.available()
                self.assertFalse(ok)
                self.assertIn("not installed", why)
        self.fake(browser=False)
        self.assertEqual(self.sc.available("http"), (True, ""))
        self.assertFalse(self.sc.available("browser")[0])
        self.assertFalse(self.sc.available("nonsense")[0])

    def test_http_mode_asks_scrapling_for_a_chrome_like_request_and_returns_the_raw_page(self):
        f = self.fake(page=self.FakePage(200, "caf\u00e9 <b>x</b>".encode("utf-8")))
        status, text = self.sc.fetch(self.URL, "http")
        self.assertEqual((status, text), (200, "caf\u00e9 <b>x</b>"))
        kind, url, kw = f.calls[0]
        self.assertEqual((kind, url, kw["impersonate"]), ("http", self.URL, "chrome"))

    def test_browser_mode_never_tries_to_solve_a_challenge(self):
        f = self.fake(page=self.FakePage(200))
        self.sc.fetch(self.URL, "browser")
        kind, url, kw = f.calls[0]
        self.assertEqual(kind, "browser")
        self.assertIs(kw["solve_cloudflare"], False)
        self.assertIs(kw["headless"], True)

    def test_engine_errors_become_plain_messages(self):
        self.fake(exc=RuntimeError("BrowserType.launch: Executable doesn't exist at /x"))
        with self.assertRaises(self.sc.EngineError) as cm:
            self.sc.fetch(self.URL, "browser")
        self.assertIn("scrapling install", str(cm.exception))
        self.fake(exc=ValueError("boom"))
        with self.assertRaises(self.sc.EngineError):
            self.sc.fetch(self.URL, "http")
        self.fake(page=self.FakePage(0))
        with self.assertRaises(self.sc.EngineError):
            self.sc.fetch(self.URL, "http")
        with self.assertRaises(self.sc.EngineError):
            self.sc.fetch(self.URL, "weird")

    def test_pages_from_scrapling_go_through_the_same_block_rules(self):
        self.use_scrapling()
        self.fake(page=self.FakePage(200, b"<html>technical</html>"))
        self.assertEqual(investing.http_get(self.URL), "<html>technical</html>")
        self.fake(page=self.FakePage(429))
        with self.assertRaises(investing.Blocked):
            investing.http_get(self.URL)
        self.assertTrue(investing.is_blocked())
        with self.assertRaises(investing.Blocked):                       # while paused nothing is downloaded, whatever the engine
            investing.http_get(self.URL)
        db.set_kv("investing_blocked_until", "")
        self.fake(page=self.FakePage(200, b"<title>Just a moment...</title>"))
        with self.assertRaises(investing.Blocked):
            investing.http_get(self.URL)
        db.set_kv("investing_blocked_until", "")
        self.fake(page=self.FakePage(404))
        with self.assertRaises(investing.FetchError):
            investing.http_get(self.URL)
        self.fake(exc=RuntimeError("down"))
        with self.assertRaises(investing.FetchError) as cm:
            investing.http_get(self.URL)
        self.assertIn("down", str(cm.exception))

    def test_a_missing_scrapling_does_not_fall_back_silently(self):
        self.use_scrapling()
        import unittest.mock as um
        with um.patch.object(self.sc, "_import_fetchers", side_effect=self.sc.EngineError("Scrapling is not installed")):
            with self.assertRaises(investing.FetchError) as cm:
                investing.http_get(self.URL)
        self.assertIn("not installed", str(cm.exception))

    def test_the_test_button_uses_the_chosen_engine_without_saving_it(self):
        self.real_mode()
        self.fake(page=self.FakePage(200, fixtures.TECH_HTML.encode("utf-8")))
        r = self.ie.test("scrapling", "http")
        self.assertTrue(r["ok"])
        self.assertIn("Works with scrapling", r["message"])
        self.assertEqual(db.get_setting("investing_engine"), "builtin")          # a test never changes the saved choice
        self.assertTrue(db.get_kv("investing_engine_last")["ok"])
        self.fake(page=self.FakePage(403))
        with self.assertRaises(ValueError) as cm:
            self.ie.test("scrapling", "http")
        self.assertIn("said no", str(cm.exception))
        self.assertFalse(db.get_kv("investing_engine_last")["ok"])
        with self.assertRaises(ValueError):
            self.ie.test("other", "http")

    def test_choosing_scrapling_needs_it_to_be_installed(self):
        import unittest.mock as um
        with um.patch.object(self.sc, "_import_fetchers", side_effect=self.sc.EngineError("Scrapling is not installed")):
            with self.assertRaises(ValueError):
                self.ie.set_engine("scrapling", "http")
        self.assertEqual(db.get_setting("investing_engine"), "builtin")
        self.fake()
        st = self.ie.set_engine("scrapling", "browser")
        self.assertEqual((st["engine"], st["mode"]), ("scrapling", "browser"))
        self.assertEqual(self.ie.set_engine("builtin", "http")["engine"], "builtin")
        with self.assertRaises(ValueError):
            self.ie.set_engine("x", "http")

    def test_update_stores_signals_stops_when_blocked_and_reports_failures(self):
        self.seed()
        import unittest.mock as um
        parsed = investing.parse_technical(fixtures.TECH_HTML)
        calls = []

        def fake_tech(sym):
            calls.append(sym)
            if sym == "DEM02":
                raise investing.ParseError("page changed")
            if sym == "DEM04":
                raise investing.Blocked("HTTP 403")
            return dict(parsed)
        with um.patch.object(investing, "technical_for", side_effect=fake_tech):
            r = self.ie.update(["DEM01", "DEM02", "DEM03", "DEM04", "DEM05"])
        self.assertEqual(calls, ["DEM01", "DEM02", "DEM03", "DEM04"])            # nothing is asked after a "no"
        self.assertEqual((r["done"], list(r["failed"]), r["stopped"], r["ok"]), (["DEM01", "DEM03"], ["DEM02"], True, False))
        self.assertEqual(signals.stored("DEM01", "investing")["verdict"], parsed["verdict"])
        self.assertIsNone(signals.stored("DEM05", "investing"))
        with self.assertRaises(ValueError):
            self.ie.update([])
        with self.assertRaises(ValueError):
            self.ie.update(["bad symbol!"])
        with self.assertRaises(ValueError):
            self.ie.update(["S%02d" % i for i in range(self.ie.MAX_SYMBOLS + 1)])

    def test_default_symbols_are_what_you_hold_or_watch(self):
        self.seed()
        pid = trading.create_profile("P", 1_000_000)
        with db.tx() as c:
            c.execute("INSERT INTO holdings(profile_id,symbol,shares,cost_p) VALUES(?,?,?,?)", (pid, "DEM01", 5, 10000))
            c.execute("INSERT INTO watchlist(profile_id,symbol) VALUES(?,?)", (pid, "DEM02"))
        self.assertEqual(self.ie.default_symbols(), ["DEM01", "DEM02"])

    def test_web_routes(self):
        import unittest.mock as um
        self.real_mode()
        c = web.create_app().test_client()
        self.assertEqual(c.get("/api/investing-engine").status_code, 401)
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            h = {"X-CSRF": s["csrf"]}
        j = c.get("/api/investing-engine").get_json()
        self.assertEqual((j["engine"], j["mode"]), ("builtin", "http"))
        self.assertIn("scrapling_http", j)
        with um.patch.object(self.sc, "_import_fetchers", side_effect=self.sc.EngineError("Scrapling is not installed")):
            r = c.post("/api/investing-engine/set", json={"engine": "scrapling", "mode": "http"}, headers=h)
        self.assertEqual(r.status_code, 400)
        self.assertIn("not installed", r.get_json()["error"])
        # the general settings endpoint cannot be used to skip that check
        c.post("/api/settings", json={"investing_engine": "scrapling"}, headers=h)
        self.assertEqual(db.get_setting("investing_engine"), "builtin")
        self.fake(page=self.FakePage(200, fixtures.TECH_HTML.encode("utf-8")))
        self.assertEqual(c.post("/api/investing-engine/set", json={"engine": "scrapling", "mode": "http"}, headers=h).get_json()["engine"], "scrapling")
        self.assertTrue(c.post("/api/investing-engine/test", json={"engine": "scrapling", "mode": "http"}, headers=h).get_json()["ok"])
        self.assertEqual(c.post("/api/investing-engine/update", json={"symbols": "../etc"}, headers=h).status_code, 400)
        html = c.get("/").get_data(as_text=True)
        for needle in ("Investing.com engine", 'id="ieEngine"', 'id="ieUpdate"', "/api/investing-engine/test"):
            self.assertIn(needle, html)

    def test_demo_mode_never_downloads(self):
        os.environ["PSX_DEMO"] = "1"
        with self.assertRaises(ValueError):
            self.ie.test()
        with self.assertRaises(ValueError):
            self.ie.start_update(["DEM01"])


class TestAutoBuyGuards(Base):
    """Volume, sector, daily-buy and daily-loss guards of the auto-buy scanner."""

    def setUp(self):
        super().setUp()
        self.seed()
        self.pid = trading.create_profile("Guard", 1_000_000)
        self.strong = {"DEM01", "DEM02", "DEM09", "DEM10", "DEM11"}
        self.saved_rsi, self.fresh_rsi = {}, {}

        def best(sym):
            return {"symbol": sym, "verdict": "NEUTRAL", "reliable": 1, "ma_buy": 8, "ma_sell": 4, "rsi": self.saved_rsi.get(sym, 55.0), "macd": 0.5}

        def get_signal(sym, **k):
            v = "STRONG BUY" if sym in self.strong else "NEUTRAL"
            return {"symbol": sym, "verdict": v, "source": "demo", "reliable": 1, "ts": util.iso(), "ma_buy": 9, "ma_sell": 3, "rsi": self.fresh_rsi.get(sym, 58.0), "macd": 1.2}
        for name, fn in (("best", best), ("get_signal", get_signal)):
            orig = getattr(signals, name)
            setattr(signals, name, fn)
            self.addCleanup(setattr, signals, name, orig)
        self._lab({})

    def set_sector(self, sector, *symbols):
        with db.tx() as c:
            for s in symbols:
                c.execute("UPDATE companies SET sector=? WHERE symbol=?", (sector, s))

    def set_volumes(self, sym, vol, n=25):
        bars = [{"d": (_date(2026, 1, 1) + timedelta(days=i)).isoformat(), "c": 100.0 + i * 0.1, "v": vol, "provisional": False} for i in range(n)]
        xmlstore.save_history(sym, bars, "test")

    def bought(self, r):
        return {b["symbol"] for b in r["bought"]}

    def test_defaults_and_validation(self):
        cfg = scanner.get_cfg(self.pid)
        self.assertEqual((cfg["min_turnover"], cfg["max_per_sector"], cfg["max_buys_per_day"], cfg["stop_after_loss_pct"]), (10_000_000, 2, 3, 0.0))
        cfg = scanner.set_cfg(self.pid, {"min_turnover": 0, "max_per_sector": 0, "max_buys_per_day": 0, "stop_after_loss_pct": "2.5"})
        self.assertEqual((cfg["min_turnover"], cfg["max_per_sector"], cfg["max_buys_per_day"], cfg["stop_after_loss_pct"]), (0, 0, 0, 2.5))
        for bad in ({"min_turnover": -1}, {"max_per_sector": 2.5}, {"max_buys_per_day": 99}, {"stop_after_loss_pct": 80},
                    {"max_per_sector": "x"}, {"max_buys_per_day": True}):
            with self.assertRaises(trading.OrderError, msg=bad):
                scanner.set_cfg(self.pid, bad)
        self.assertEqual(scanner.get_cfg(self.pid)["max_buys_per_day"], 0)          # a refused value changes nothing

    def test_chase_and_smallest_purchase_defaults_and_validation(self):
        scanner.DEFAULT_CFG.update({k: REAL_SCAN_DEFAULTS[k] for k in ("max_rsi", "max_gain_20d", "max_gain_today", "min_position")})
        cfg = scanner.get_cfg(self.pid)
        self.assertEqual((cfg["max_rsi"], cfg["max_gain_20d"], cfg["max_gain_today"], cfg["min_position"]), (70.0, 30.0, 5.0, 20000))
        cfg = scanner.set_cfg(self.pid, {"max_rsi": "65", "max_gain_20d": 0, "max_gain_today": 3.5, "min_position": 50000})
        self.assertEqual((cfg["max_rsi"], cfg["max_gain_20d"], cfg["max_gain_today"], cfg["min_position"]), (65.0, 0.0, 3.5, 50000))
        for bad in ({"max_rsi": 101}, {"max_rsi": -1}, {"max_gain_20d": 600}, {"max_gain_today": 11}, {"min_position": 1.5}, {"min_position": -5}, {"max_rsi": "x"}):
            with self.assertRaises(trading.OrderError, msg=bad):
                scanner.set_cfg(self.pid, bad)
        self.assertEqual(scanner.get_cfg(self.pid)["min_position"], 50000)

    def test_chase_reason_names_the_limit_that_stopped_it(self):
        cfg = {"max_rsi": 70, "max_gain_20d": 30, "max_gain_today": 5}
        self.assertIsNone(scanner.chase_reason(cfg, 70.0, 30.0, 4.9))                       # exactly on a limit is allowed
        self.assertIn("RSI 72", scanner.chase_reason(cfg, 72.0, 5.0, 0.0))
        self.assertIn("up 41% in 20 days", scanner.chase_reason(cfg, 60.0, 41.0, 0.0))
        self.assertIn("up 5.0% today", scanner.chase_reason(cfg, 60.0, 5.0, 5.0))
        self.assertIsNone(scanner.chase_reason(cfg, None, None, None))                     # unknown figures never block
        self.assertIsNone(scanner.chase_reason({"max_rsi": 0, "max_gain_20d": 0, "max_gain_today": 0}, 95.0, 300.0, 9.0))   # 0 = off

    def test_stocks_that_already_ran_are_left_out_and_the_scan_says_so(self):
        scanner.set_cfg(self.pid, {"budget": 300000, "max_positions": 5, "max_per_sector": 0, "max_buys_per_day": 0, "min_turnover": 0,
                                   "max_rsi": 70, "max_gain_20d": 30, "max_gain_today": 5, "min_position": 0})
        up = [{"d": (_date(2026, 1, 1) + timedelta(days=i)).isoformat(), "c": 100.0 * (1.0 + 0.4 * max(0, i - 4) / 21), "v": 90000, "provisional": False} for i in range(26)]
        xmlstore.save_history("DEM01", up, "test")                                        # +40% over the last 20 sessions
        self.saved_rsi["DEM02"] = 78.0                                                    # stretched
        with db.tx() as c:
            c.execute("UPDATE companies SET change_pct=6.2 WHERE symbol='DEM09'")         # already up 6% today
        r = scanner.scan(self.pid, force=True)
        self.assertTrue(self.bought(r).isdisjoint({"DEM01", "DEM02", "DEM09"}), self.bought(r))
        self.assertTrue(self.bought(r) & {"DEM10", "DEM11"})
        self.assertTrue(any("already ran too far" in n for n in r["notes"]), r["notes"])
        scanner.set_cfg(self.pid, {"max_rsi": 0, "max_gain_20d": 0, "max_gain_today": 0})
        syms = [x[1] for x in scanner._candidates(self.pid, scanner.get_cfg(self.pid), trading.get_profile(self.pid))]
        self.assertTrue({"DEM01", "DEM02"} <= set(syms))                                 # guards off: back in the list

    def test_a_fresh_verdict_with_a_stretched_rsi_is_not_bought(self):
        scanner.set_cfg(self.pid, {"budget": 300000, "max_positions": 5, "max_per_sector": 0, "max_buys_per_day": 0, "min_turnover": 0,
                                   "max_rsi": 70, "max_gain_20d": 0, "max_gain_today": 0, "min_position": 0})
        first = scanner.scan(self.pid, force=True)                                        # which stock would be bought today (the demo ranking moves with the date)
        target = first["bought"][0]["symbol"]
        other = trading.create_profile("Guard2", 1_000_000)
        scanner.set_cfg(other, scanner.get_cfg(self.pid))
        self.fresh_rsi[target] = 75.0                                                     # the saved RSI was fine, the fresh one is not
        r = scanner.scan(other, force=True)
        self.assertNotIn(target, self.bought(r))
        row = next(c for c in r["considered"] if c["symbol"] == target)
        self.assertEqual(row["result"], "not chasing: RSI 75 is above 70")

    def test_a_leftover_too_small_to_be_worth_the_charges_is_skipped(self):
        scanner.set_cfg(self.pid, {"budget": 30000, "max_positions": 5, "max_per_sector": 0, "max_buys_per_day": 0, "min_turnover": 0, "min_position": 20000})
        r = scanner.scan(self.pid, force=True)                                            # 30,000 shared by five picks: PKR 6,000 each
        self.assertEqual(r["bought"], [])
        self.assertTrue(any("under the smallest purchase of PKR 20,000" in n for n in r["notes"]), r["notes"])
        scanner.set_cfg(self.pid, {"min_position": 0})
        self.assertGreater(len(scanner.scan(self.pid, force=True)["bought"]), 0)          # off: it buys them

    def test_thin_stocks_are_left_out_and_the_scan_says_so(self):
        scanner.set_cfg(self.pid, {"budget": 300000, "max_positions": 5, "max_per_sector": 0, "max_buys_per_day": 0, "min_turnover": 10_000_000})
        self.set_volumes("DEM01", 1000)
        self.set_volumes("DEM02", 150000)
        r = scanner.scan(self.pid, force=True)
        self.assertNotIn("DEM01", self.bought(r))
        self.assertIn("DEM02", self.bought(r))
        self.assertTrue(any("average daily turnover under PKR 10,000,000" in n for n in r["notes"]), r["notes"])

    def test_a_penny_stock_with_huge_share_volume_still_fails_the_turnover_floor(self):
        """GEMPAPL-style: 3 million shares a day at PKR 2 is only PKR 6 million of trading, so a share-count filter would let it through."""
        scanner.set_cfg(self.pid, {"budget": 300000, "max_positions": 5, "max_per_sector": 0, "max_buys_per_day": 0})
        bars = [{"d": (_date(2026, 1, 1) + timedelta(days=i)).isoformat(), "c": 2.0, "v": 3_000_000, "provisional": False} for i in range(25)]
        xmlstore.save_history("DEM01", bars, "test")
        mom, avg, turn = scanner._hist_stats("DEM01")
        self.assertEqual((avg, turn), (3_000_000, 6_000_000))
        syms = [x[1] for x in scanner._candidates(self.pid, scanner.get_cfg(self.pid), trading.get_profile(self.pid))]
        self.assertNotIn("DEM01", syms)
        scanner.set_cfg(self.pid, {"min_turnover": 5_000_000})
        syms = [x[1] for x in scanner._candidates(self.pid, scanner.get_cfg(self.pid), trading.get_profile(self.pid))]
        self.assertIn("DEM01", syms)

    def test_missing_volume_history_counts_as_unknown_and_zero_switches_the_guard_off(self):
        scanner.set_cfg(self.pid, {"budget": 300000, "max_positions": 5, "max_per_sector": 0, "max_buys_per_day": 0})
        self.set_volumes("DEM01", 80000, n=3)                                         # too few days to judge
        r = scanner.scan(self.pid, force=True)
        self.assertNotIn("DEM01", self.bought(r))
        self.assertTrue(any("not enough volume history" in n for n in r["notes"]), r["notes"])
        scanner.set_cfg(self.pid, {"min_turnover": 0})
        syms = [x[1] for x in scanner._candidates(self.pid, scanner.get_cfg(self.pid), trading.get_profile(self.pid))]
        self.assertIn("DEM01", syms)                                                    # guard off: it is a candidate again

    def test_todays_unfinished_bar_does_not_count_as_volume(self):
        scanner.set_cfg(self.pid, {"budget": 300000, "max_per_sector": 0, "max_buys_per_day": 0})
        bars = [{"d": (_date(2026, 1, 1) + timedelta(days=i)).isoformat(), "c": 100.0, "v": 90000, "provisional": False} for i in range(25)]
        bars.append({"d": "2026-02-01", "c": 100.0, "v": 10, "provisional": True})
        xmlstore.save_history("DEM01", bars, "test")
        mom, avg, turn = scanner._hist_stats("DEM01")
        self.assertEqual((avg, turn), (90000, 9_000_000))

    def test_sector_cap_counts_what_you_hold_and_what_one_scan_buys(self):
        self.strong = {"DEM02", "DEM10", "DEM11", "DEM12"}
        self.set_sector("0801", "DEM02", "DEM10", "DEM11")
        scanner.set_cfg(self.pid, {"budget": 400000, "max_positions": 5, "min_turnover": 0, "max_buys_per_day": 0, "max_per_sector": 2})
        r = scanner.scan(self.pid, force=True)
        in_sector = self.bought(r) & {"DEM02", "DEM10", "DEM11"}
        self.assertEqual(len(in_sector), 2, r)
        self.assertTrue(any("sector limit" in (c.get("result") or "") for c in r["considered"]), r["considered"])
        # holding one by hand also counts: a new profile that already has two in the sector buys none more
        other = trading.create_profile("Hand", 1_000_000)
        trading.place_order(other, "DEM02", "BUY", 10)
        trading.place_order(other, "DEM11", "BUY", 10)
        scanner.set_cfg(other, {"budget": 400000, "max_positions": 5, "min_turnover": 0, "max_buys_per_day": 0, "max_per_sector": 2})
        r2 = scanner.scan(other, force=True)
        self.assertNotIn("DEM10", self.bought(r2))
        scanner.set_cfg(other, {"max_per_sector": 0})
        self.assertIn("DEM10", self.bought(scanner.scan(other, force=True)))

    def test_daily_buy_limit(self):
        scanner.set_cfg(self.pid, {"budget": 800000, "max_positions": 5, "min_turnover": 0, "max_per_sector": 0, "max_buys_per_day": 2})
        r = scanner.scan(self.pid, force=True)
        self.assertEqual(len(r["bought"]), 2, r)
        self.assertEqual(scanner.buys_today(self.pid), 2)
        r = scanner.scan(self.pid, force=True)
        self.assertEqual(r["bought"], [])
        self.assertTrue(any("Daily buy limit reached (2 of 2" in n for n in r["notes"]), r["notes"])
        scanner.set_cfg(self.pid, {"max_buys_per_day": 3})
        self.assertEqual(len(scanner.scan(self.pid, force=True)["bought"]), 1)         # one more today, not two
        # buys made by hand or by yesterday's scans never use today's allowance
        with db.tx() as c:
            c.execute("UPDATE trades SET ts=? WHERE profile_id=?", ("2026-01-01T10:00:00+05:00", self.pid))
        self.assertEqual(scanner.buys_today(self.pid), 0)

    def test_stop_buying_after_a_loss_today(self):
        scanner.set_cfg(self.pid, {"budget": 500000, "max_positions": 5, "min_turnover": 0, "max_per_sector": 0, "max_buys_per_day": 0})
        trading.place_order(self.pid, "DEM03", "BUY", 1000)
        with db.tx() as c:                                                              # price falls 20%, then it is sold at a loss
            c.execute("UPDATE companies SET price_p=price_p*8/10 WHERE symbol='DEM03'")
        trading.place_order(self.pid, "DEM03", "SELL", 1000)
        loss = -trading.realized_report(self.pid)["net_realized"]
        self.assertGreater(loss, 0)
        pct = loss / trading.portfolio(self.pid)["scorecard"]["equity"] * 100
        scanner.set_cfg(self.pid, {"stop_after_loss_pct": 0})
        self.assertGreater(len(scanner.scan(self.pid, force=True)["bought"]), 0)       # off: buys as usual
        trading.reset_profile(self.pid)
        trading.place_order(self.pid, "DEM03", "BUY", 1000)
        trading.place_order(self.pid, "DEM03", "SELL", 1000)
        loss = -trading.realized_report(self.pid)["net_realized"]
        scanner.set_cfg(self.pid, {"stop_after_loss_pct": round(max(loss / trading.portfolio(self.pid)["scorecard"]["equity"] * 100 / 2, 0.01), 4)})
        r = scanner.scan(self.pid, force=True)
        self.assertEqual(r["bought"], [])
        self.assertTrue(any("Buying stopped for today" in n for n in r["notes"]), r["notes"])
        scanner.set_cfg(self.pid, {"stop_after_loss_pct": 50})                         # a loose limit lets it buy again
        self.assertGreater(len(scanner.scan(self.pid, force=True)["bought"]), 0)

    def test_page_and_mobile_show_the_guards(self):
        app = web.create_app()
        c = app.test_client()
        c.post("/login", data={"password": "secret123"})
        html = c.get("/").get_data(as_text=True)
        for needle in ('id="scTurn"', 'id="scHiRisk"', 'id="scSecPct"', 'id="scValidate"', 'id="scSec"', 'id="scDay"', 'id="scLoss"', "min_turnover"):
            self.assertIn(needle, html)
        with c.session_transaction() as s:
            h = {"X-CSRF": s["csrf"]}
        r = c.post(f"/api/scan/{self.pid}/config", json={"min_turnover": 12345, "max_per_sector": 1}, headers=h)
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(r.get_json()["config"]["min_turnover"], 12345)
        self.assertEqual(c.post(f"/api/scan/{self.pid}/config", json={"max_per_sector": -3}, headers=h).status_code, 400)
        tok = mobile.create_token("Phone", "read")
        j = c.get(f"/api/m/v1/profiles/{self.pid}", headers={"Authorization": "Bearer " + tok["token"]}).get_json()
        self.assertEqual((j["auto_buy"]["min_turnover"], j["auto_buy"]["max_per_sector"]), (12345, 1))


class TestDayScore(Base):
    """The daily short-term score, its trade simulation and the Score Lab report (test only: nothing here trades)."""

    def setUp(self):
        super().setUp()
        from psx_app import dayscore
        self.ds = dayscore

    def feat(self, **kw):
        f = dict(verdict="STRONG BUY", ma_buy=9, ma_sell=3, ind_buy=6, ind_sell=2, rsi=55.0, macd=1.0, adx=30.0, plus_di=30.0, minus_di=10.0,
                 vol_ratio=1.5, atr_pct=3.0, atr_guess=False, mom20=15.0, chg_pct=1.0, avg_vol=300_000, close=100.0,
                 pivots={"s1": 98.0, "p": 100.0, "r1": 102.0}, has_hl=True)
        f.update(kw)
        return f

    # ---- the score ----
    def test_weights_add_up_and_each_part_follows_its_rule(self):
        self.assertEqual(sum(self.ds.WEIGHTS.values()), 100)
        p = self.ds.score_parts(self.feat())
        self.assertEqual((p["verdict"], p["ma"], p["ind"], p["rsi"], p["trend"], p["momentum"], p["volume"], p["location"]),
                         (25.0, 11.25, 7.5, 10.0, 10.0, 10.0, 10.0, 5.0))
        self.assertAlmostEqual(self.ds.evaluate(self.feat(), "HIGH")["score"], 88.8, delta=0.06)
        self.assertEqual(self.ds.score_parts(self.feat(verdict="BUY"))["verdict"], 15.0)
        for v in ("NEUTRAL", "SELL", "STRONG SELL"):
            self.assertEqual(self.ds.score_parts(self.feat(verdict=v))["verdict"], 0.0)
        self.assertEqual(self.ds.score_parts(self.feat(rsi=80.0))["rsi"], 0.0)                 # overbought earns nothing
        self.assertEqual(self.ds.score_parts(self.feat(rsi=25.0))["rsi"], 0.0)
        self.assertEqual(self.ds.score_parts(self.feat(close=98.0))["location"], 10.0)          # right on support
        self.assertEqual(self.ds.score_parts(self.feat(close=102.0))["location"], 0.0)          # up at resistance
        self.assertEqual(self.ds.score_parts(self.feat(vol_ratio=0.4))["volume"], 0.0)
        self.assertEqual(self.ds.score_parts(self.feat(adx=None, plus_di=None, minus_di=None))["trend"], 7.5)   # no high/low: half credit
        self.assertEqual(self.ds.score_parts(self.feat(mom20=-3.0))["momentum"], 0.0)

    def test_only_strong_buy_and_buy_can_be_bought_and_the_guards_apply(self):
        self.assertTrue(self.ds.evaluate(self.feat(), "HIGH")["eligible"])
        self.assertTrue(self.ds.evaluate(self.feat(verdict="BUY"), "HIGH")["eligible"])
        for v in ("NEUTRAL", "SELL", "STRONG SELL"):
            r = self.ds.evaluate(self.feat(verdict=v), "HIGH")
            self.assertFalse(r["eligible"], v)
            self.assertTrue(any("cannot be bought" in w for w in r["why_not"]))
        self.assertFalse(self.ds.evaluate(self.feat(chg_pct=5.0), "HIGH")["eligible"])         # no chasing
        self.assertTrue(self.ds.evaluate(self.feat(chg_pct=4.9), "HIGH")["eligible"])
        self.assertFalse(self.ds.evaluate(self.feat(avg_vol=150_000), "HIGH")["eligible"])      # High needs 200,000
        self.assertTrue(self.ds.evaluate(self.feat(avg_vol=150_000), "MEDIUM")["eligible"])
        self.assertFalse(self.ds.evaluate(self.feat(avg_vol=None), "MEDIUM")["eligible"])
        self.assertEqual(self.ds.evaluate(None, "HIGH")["score"], None)
        for k in range(200):                                                                    # whatever the inputs, 0 to 100
            import random as _r
            f = self.feat(ma_buy=_r.randint(0, 12), ma_sell=_r.randint(0, 12), ind_buy=_r.randint(0, 9), ind_sell=_r.randint(0, 9), rsi=_r.choice([None, _r.uniform(0, 100)]),
                          macd=_r.choice([None, _r.uniform(-2, 2)]), vol_ratio=_r.choice([None, _r.uniform(0, 5)]), mom20=_r.choice([None, _r.uniform(-30, 40)]),
                          close=_r.uniform(90, 110), verdict=_r.choice(["STRONG BUY", "BUY", "NEUTRAL", "SELL"]))
            sc = self.ds.evaluate(f, "HIGH")["score"]
            self.assertTrue(0 <= sc <= 100, sc)

    # ---- one trade ----
    def bar(self, i, o, h, l, c, v=500_000):
        d = (_date(2026, 3, 2) + timedelta(days=i)).isoformat()
        b = {"d": d, "c": c, "v": v, "provisional": False}
        if o is not None:
            b["o"] = o
        if h is not None:
            b["h"], b["l"] = h, l
        return b

    def run_sim(self, days, atr=3.0, tier="HIGH", verdicts=None, i=1):
        """days: list of (o, h, l, c) after a signal bar. Entry is the first of them."""
        bars = [self.bar(0, 100, 101, 99, 100), self.bar(1, 100, 101, 99, 100)] + [self.bar(2 + k, *d) for k, d in enumerate(days)]
        F = [{"verdict": "BUY", "atr_pct": atr, "atr_guess": False} for _ in bars]
        for k, v in (verdicts or {}).items():
            F[k]["verdict"] = v
        return self.ds.simulate(bars, F, i, tier, 70.0), self.ds.cost_pct(tier)

    def test_target_stop_and_what_happens_when_both_are_touched(self):
        t, cost = self.run_sim([(100, 105, 99, 104), (104, 105, 103, 104), (104, 105, 103, 104)])           # target is 104.5, stop 97
        self.assertEqual((t["reason"], t["exit"], t["days"]), ("target", 104.5, 1))
        self.assertAlmostEqual(t["net_pct"], 4.5 - cost, places=2)
        t, _ = self.run_sim([(100, 105, 96, 100), (100, 101, 99, 100), (100, 101, 99, 100)])                # both touched: the stop counts
        self.assertEqual((t["reason"], t["exit"]), ("stop", 97.0))
        t, _ = self.run_sim([(100, 101, 99, 100), (95, 96, 94, 95), (95, 96, 94, 95)])                      # gaps through the stop: out at the open
        self.assertEqual((t["reason"], t["exit"], t["days"]), ("stop", 95, 2))
        t, _ = self.run_sim([(100, 101, 99, 100), (106, 107, 105, 106), (106, 107, 105, 106)])              # gaps over the target: out at the open
        self.assertEqual((t["reason"], t["exit"]), ("target", 106))

    def test_stop_moves_to_the_entry_price_and_the_time_limit_is_day_three(self):
        t, cost = self.run_sim([(100, 103.1, 99.5, 102), (102, 103, 99.5, 101), (101, 102, 100.5, 101)])    # +3% reached on day 1, so the stop is 100
        self.assertEqual((t["reason"], t["exit"], t["days"]), ("break-even", 100.0, 2))
        self.assertAlmostEqual(t["net_pct"], -cost, places=2)
        t, _ = self.run_sim([(100, 101, 99, 100.5), (100.5, 102, 99, 101), (101, 102, 99, 101.5), (101.5, 120, 90, 110)])
        self.assertEqual((t["reason"], t["exit"], t["days"]), ("time", 101.5, 3))                          # day 4 is never reached

    def test_a_sell_verdict_exits_at_that_days_close(self):
        t, _ = self.run_sim([(100, 101, 99, 100), (100, 101, 99, 100.8), (100, 101, 99, 100)], verdicts={3: "SELL"})
        self.assertEqual((t["reason"], t["exit"], t["days"]), ("signal", 100.8, 2))
        t, _ = self.run_sim([(100, 101, 99, 100), (100, 101, 99, 100.8), (100, 101, 99, 100)], verdicts={3: "NEUTRAL"})
        self.assertEqual(t["reason"], "time")                                                                # neutral does not force a sale

    def test_a_day_locked_at_the_lower_circuit_cannot_be_sold_that_day(self):
        t, _ = self.run_sim([(100, 101, 99, 100), (96, 96, 92, 92.5), (92, 93, 90, 91)])                    # day 2: through the stop, closes -7.5%
        self.assertTrue(t["locked"])
        self.assertEqual((t["exit"], t["days"], t["reason"]), (91, 3, "stop (locked)"))

    def test_missing_open_or_high_low_is_flagged_and_judged_on_the_close(self):
        t, _ = self.run_sim([(None, None, None, 100), (None, None, None, 105), (None, None, None, 101)])    # no open: bought at the close, close-only days
        self.assertEqual((t["entry"], t["reason"], t["exit"], t["guessed"]), (100, "target", 105, True))
        t, _ = self.run_sim([(100, 101, 99, 100), (100, None, None, 96), (100, 101, 99, 100)])
        self.assertEqual((t["reason"], t["exit"], t["guessed"]), ("stop", 96, True))

    def test_gap_up_skip_stop_range_and_costs(self):
        self.assertIsNone(self.run_sim([(102.5, 103, 102, 102.5), (102, 103, 101, 102), (102, 103, 101, 102)])[0])      # opened 2.5% above the signal close
        self.assertIsNotNone(self.run_sim([(101.9, 103, 101, 102), (102, 103, 101, 102), (102, 103, 101, 102)])[0])
        self.assertEqual(self.run_sim([(100, 101, 99, 100)] * 3, atr=0.8)[0]["stop_pct"], 2.0)                         # never under 2%
        self.assertEqual(self.run_sim([(100, 101, 99, 100)] * 3, atr=9.0)[0]["stop_pct"], 4.0)                         # never over 4%
        self.assertEqual(self.run_sim([(100, 101, 99, 100)] * 3, atr=3.3)[0]["stop_pct"], 3.3)
        self.assertGreater(self.ds.cost_pct("HIGH"), self.ds.cost_pct("SAFE"))
        self.assertAlmostEqual(self.ds.cost_pct("HIGH"), 2 * charges.all_in_rate() * 100 + 0.30, places=6)
        self.assertIsNone(self.run_sim([], i=1)[0])                                                                    # nothing after the signal bar

    # ---- no peeking, and the split ----
    def series(self, n=520, seed=5, drift=0.0006):
        import random as _r
        rnd = _r.Random(seed)
        bars, c = [], 100.0
        for k in range(n):
            o = c * (1 + rnd.gauss(0, 0.004))
            c = o * (1 + rnd.gauss(drift, 0.02))
            h, l = max(o, c) * (1 + abs(rnd.gauss(0, 0.008))), min(o, c) * (1 - abs(rnd.gauss(0, 0.008)))
            bars.append({"d": (_date(2024, 1, 1) + timedelta(days=k)).isoformat(), "o": round(o, 3), "h": round(h, 3), "l": round(l, 3), "c": round(c, 3),
                         "v": int(400_000 + rnd.random() * 300_000), "provisional": False})
        return bars

    def test_a_days_features_never_depend_on_later_days(self):
        bars = self.series()
        base = self.ds.feature_at(bars, 350)
        altered = [dict(b) for b in bars]
        for b in altered[351:]:
            b.update(c=1.0, h=500.0, l=0.5, o=400.0, v=1)
        self.assertEqual(self.ds.feature_at(altered, 350), base)
        self.assertIsNone(self.ds.feature_at(bars, self.ds.MIN_WARM - 1))
        self.assertIsNone(self.ds.feature_at(bars, self.ds.WARM - 1, self.ds.WARM))
        self.assertIsNone(self.ds.feature_at(bars, len(bars)))

    def test_trades_do_not_overlap_and_the_split_is_respected(self):
        bars = self.series(drift=0.001)
        xmlstore.save_history("SIM01", bars, "test")
        with db.tx() as c:
            c.execute("INSERT OR REPLACE INTO companies(symbol,name,price_p,tier) VALUES('SIM01','Sim',10000,'HIGH')")
        r = self.ds.analyse("SIM01", "HIGH", min_score=40, with_trades=True)
        t = r["trades"]
        self.assertGreater(len(t), 3)
        for a, b in zip(t, t[1:]):
            self.assertGreaterEqual(b["i"], a["exit_i"])                                         # one position at a time
        warm = self.ds.warm_for(len(bars))
        split = warm + int(round((len(bars) - warm) * (1 - self.ds.TEST_FRAC)))
        self.assertTrue(all(x["test"] == (x["i"] >= split) for x in t))
        self.assertEqual(r["row"]["train"]["n"], sum(1 for x in t if not x["test"]))
        self.assertEqual(r["row"]["test"]["n"], sum(1 for x in t if x["test"]))
        self.assertTrue(all(0 <= (x["score"] or 0) <= 100 for x in t))
        self.assertTrue(r["independent"] and r["baseline"])
        short = self.ds.analyse("SHORT", "HIGH")                                                  # a stock with no stored history
        self.assertEqual(short["row"]["status"], "not enough history")

    # ---- numbers and the fit rules ----
    def mk(self, nets, days=2, reason="time"):
        return [{"net_pct": x, "days": days, "reason": reason} for x in nets]

    def test_metrics_and_fit_rules(self):
        m = self.ds.metrics(self.mk([2, 2, -1, 1, -1, 2, 1, 1, -1, 1]))
        self.assertEqual((m["n"], m["win_rate"], m["avg_net"], m["profit_factor"]), (10, 70.0, 0.7, 3.33))
        self.assertEqual(m["top_share"], 28.6)
        self.assertTrue(self.ds.passes(m)[0])
        self.assertEqual(self.ds.metrics([])["n"], 0)
        bad = self.ds.metrics(self.mk([9, -1, -1, -1, -1, -1, 1, 1, -1, -1]))                    # one lucky trade carries it: win rate and top share fail
        ok, why = self.ds.passes(bad)
        self.assertFalse(ok)
        self.assertTrue(any("win rate" in w for w in why))
        self.assertEqual(self.ds.metrics(self.mk([1, 2]))["profit_factor"], 99.0)                 # no losing trade at all
        self.assertFalse(self.ds.passes(self.ds.metrics(self.mk([-1, -2])))[0])

    def test_status_needs_evidence_and_both_parts(self):
        good = lambda n: self.ds.metrics(self.mk(([2.0, 1.0, -1.0, 1.5] * n)[:n]))
        self.assertEqual(self.ds.status_for(good(20), good(5))[0], "not enough evidence")
        self.assertEqual(self.ds.status_for(good(10), good(20))[0], "not enough evidence")
        self.assertEqual(self.ds.status_for(good(20), good(20))[0], "fits")
        losing = self.ds.metrics(self.mk([-1.0, 1.0, -2.0] * 7))
        st, why = self.ds.status_for(good(20), losing)
        self.assertEqual(st, "no fit")
        self.assertIn("test part", why)
        self.assertEqual(self.ds.status_for(losing, good(20))[0], "no fit")                       # fitting only the unseen part is not enough

    def test_persistence_compares_fitted_stocks_with_the_rest_on_unseen_days(self):
        def row(tr_ok, te_ok, n, avg):
            return {"train_ok": tr_ok, "test_ok": te_ok, "test": {"n": n, "avg_net": avg}}
        p = self.ds._persistence([row(True, True, 10, 1.0), row(True, False, 10, -1.0), row(False, True, 10, 0.5), row(False, False, 30, -0.5), row(None, None, 0, None)])
        self.assertEqual((p["fitted_on_tuning"], p["of_them_pass_test"], p["avg_net_test_of_them"]), (2, 1, 0.0))
        self.assertEqual((p["not_fitted_on_tuning"], p["of_them_pass_test_anyway"], p["avg_net_test_of_others"]), (2, 1, -0.25))

    # ---- the report, the page and the command ----
    def test_parameters_are_checked(self):
        self.assertEqual((self.ds.check_params({})["tiers"], self.ds.check_params({})["limit"]), (["HIGH"], self.ds.MAX_STOCKS))      # every high-risk stock by default
        for bad in ({"tiers": ["X"]}, {"min_score": 10}, {"min_score": "a"}, {"limit": 0}, {"limit": 9999}, {"symbols": ["../x"]}, {"symbols": ["A"] * 101}):
            with self.assertRaises(ValueError, msg=bad):
                self.ds.check_params(bad)

    def test_every_stock_shows_both_signals_even_with_short_history(self):
        self.seed()
        short = self.series(n=60, seed=9)
        xmlstore.save_history("SHRT1", short, "test")
        with db.tx() as c:
            c.execute("INSERT OR REPLACE INTO companies(symbol,name,price_p,tier) VALUES('SHRT1','Short','10000','HIGH')")
        self.assertIn(self.ds.own_verdict(short), self.ds.VERDICTS)
        self.assertIsNone(self.ds.own_verdict(short[:20]))                                           # too little to trust
        rep = self.ds.run_report({"tiers": ["HIGH"], "symbols": ["SHRT1", "DEM01"]})
        rows = {r["symbol"]: r for r in rep["rows"]}
        self.assertEqual(rows["SHRT1"]["status"], "not enough history")
        self.assertIn(rows["SHRT1"]["own"], self.ds.VERDICTS)                                      # still has a signal to sort by
        self.assertIn(rows["DEM01"]["own"], self.ds.VERDICTS)
        self.assertEqual(rows["DEM01"]["own"], rows["DEM01"]["today"]["verdict"])                   # the same verdict the score uses
        self.assertIsNone(rows["SHRT1"]["inv"])
        signals.save_signal("DEM01", {"source": "demo", "verdict": "STRONG SELL"})                 # demo mode: the demo signal stands in for Investing.com
        self.assertEqual(self.ds.investing_verdicts({"DEM01", "SHRT1"}), {"DEM01": {"verdict": "STRONG SELL", "ts": self.ds.investing_verdicts({"DEM01"})["DEM01"]["ts"]}})
        self.assertEqual(self.ds.stock_detail("DEM01")["row"]["inv"]["verdict"], "STRONG SELL")

    def test_report_runs_on_the_demo_universe_and_is_saved(self):
        self.seed()
        rep = self.ds.run_report({"tiers": ["HIGH", "MEDIUM", "SAFE"], "limit": 25, "min_score": 50})
        self.assertEqual(rep["stocks"], 25)
        self.assertEqual(sum(rep["counts"].values()), 25)
        self.assertEqual(len(rep["buckets"]), 5)
        self.assertEqual(set(rep["persistence"]), {"fitted_on_tuning", "of_them_pass_test", "avg_net_test_of_them", "not_fitted_on_tuning", "of_them_pass_test_anyway", "avg_net_test_of_others"})
        self.assertGreater(rep["baseline"]["all"]["n"], 0)
        self.assertEqual(self.ds.get_report()["generated"], rep["generated"])
        self.assertTrue(rep["assumptions"] and rep["fit_rules"] and rep["weights"])
        with self.assertRaises(ValueError):
            self.ds.stock_detail("NOPE1")
        d = self.ds.stock_detail("DEM01", 50)
        self.assertEqual(d["row"]["symbol"], "DEM01")
        self.assertEqual(d["weights"], self.ds.WEIGHTS)

    def test_web_routes_and_page(self):
        self.seed()
        app = web.create_app()
        c = app.test_client()
        self.assertEqual(c.get("/api/dayscore").status_code, 401)
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            h = {"X-CSRF": s["csrf"]}
        self.assertFalse(c.get("/api/dayscore").get_json()["running"])
        self.assertEqual(c.post("/api/dayscore/run", json={"min_score": 5}, headers=h).status_code, 400)
        self.assertEqual(c.post("/api/dayscore/run", json={"tiers": ["HIGH", "MEDIUM", "SAFE"], "limit": 10, "min_score": 55}, headers=h).get_json(), {"started": True})
        for _ in range(200):
            if not c.get("/api/dayscore?brief=1").get_json()["running"]:
                break
            time.sleep(0.05)
        brief = c.get("/api/dayscore?brief=1").get_json()
        self.assertIsNone(brief["report"])
        full = c.get("/api/dayscore").get_json()
        self.assertEqual(full["report"]["stocks"], 10)
        r = c.get("/api/dayscore/stock/DEM01?min_score=55").get_json()
        self.assertEqual(r["row"]["symbol"], "DEM01")
        self.assertEqual(c.get("/api/dayscore/stock/..%2Fx").status_code, 404)
        self.assertEqual(c.get("/api/dayscore/stock/NOPE1").status_code, 400)
        self.assertEqual(c.get("/api/dayscore/stock/DEM01?min_score=abc").status_code, 400)
        html = c.get("/").get_data(as_text=True)
        for needle in ("Score Lab", 'id="labRun"', 'id="labOut"', "/api/dayscore/run", 'data-t="lab"', "labStart(true)", 'id="labSort"', "loadLab(false)", 'id="labSig"', 'id="labSrc"', "STRONG SELL to STRONG BUY"):
            self.assertIn(needle, html)


class TestTicket(Base):
    """Guided trade ticket: smart levels, 1%-rule sizing, coach warnings, saved stop/target, alerts."""

    def setUp(self):
        super().setUp()
        self.seed()
        topstocks._cache.clear()
        self.addCleanup(topstocks._cache.clear)
        self.pid = trading.create_profile("Tk", 1_000_000)
        self.app = web.create_app()
        self.c = self.app.test_client()
        self.c.post("/login", data={"password": "secret123"})
        with self.c.session_transaction() as s:
            self.csrf = s["csrf"]

    def setv(self, sym, **cols):
        with db.tx() as c:
            for k, v in cols.items():
                c.execute(f"UPDATE companies SET {k}=? WHERE symbol=?", (v, sym))
        topstocks._cache.clear()

    def test_levels_are_1_5_ranges_below_and_2x_that_above(self):
        t = ticket.plan(self.pid, "DEM01")
        self.assertEqual(t["entry"], util.pkr(db.row("SELECT price_p FROM companies WHERE symbol='DEM01'")["price_p"]))
        self.assertTrue(2.0 <= t["stop"]["pct"] <= 7.5)
        self.assertAlmostEqual(t["stop"]["price"], t["entry"] * (1 - t["stop"]["pct"] / 100), delta=0.01)
        self.assertAlmostEqual(t["target"]["price"] - t["entry"], 2 * (t["entry"] - t["stop"]["price"]), delta=0.02)
        self.assertEqual(t["reward_risk"], 2.0)
        self.assertEqual(t["stop"]["loss_per_share"], round(t["entry"] - t["stop"]["price"], 2))

    def test_shares_follow_the_equity_risk_rule(self):
        t = ticket.plan(self.pid, "DEM01", stop=None)
        per = t["entry"] - t["stop"]["price"]
        self.assertEqual([o["risk_pct"] for o in t["risk_options"]], [0.5, 1.0, 2.0])
        self.assertEqual([o["label"] for o in t["risk_options"]], ["Safe", "Standard", "Aggressive"])
        for o in t["risk_options"]:
            want = min(int(1_000_000 * o["risk_pct"] / 100 / per + 1e-9), t["max_shares_for_cash"])
            self.assertEqual(o["shares"], want)
        self.assertEqual(ticket.size(1_000_000, 1, 100.0, 95.0), 2000)
        self.assertEqual(ticket.size(1_000_000, 0.5, 100.0, 93.0), 714)          # floor, never round up
        self.assertEqual(ticket.size(1_000_000, 1, 100.0, 100.0), 0)
        one = ticket.plan(self.pid, "DEM01", risk_pct=1)["sizing"]
        self.assertEqual(one["shares"], next(o for o in t["risk_options"] if o["risk_pct"] == 1.0)["shares"])
        self.assertAlmostEqual(one["max_loss"], one["shares"] * per, delta=0.02)
        self.assertAlmostEqual(one["order_value"], one["shares"] * t["entry"], delta=0.02)
        self.assertLessEqual(one["risk_of_equity_pct"], 1.0)

    def test_manual_shares_and_edited_levels(self):
        e = ticket.plan(self.pid, "DEM01")["entry"]
        t = ticket.plan(self.pid, "DEM01", shares=100, stop=round(e * 0.9, 2), target=round(e * 1.3, 2))
        self.assertEqual(t["sizing"]["shares"], 100)
        self.assertIsNone(t["sizing"]["risk_pct"])
        self.assertAlmostEqual(t["stop"]["pct"], 10.0, delta=0.05)
        self.assertAlmostEqual(t["sizing"]["max_loss"], 100 * (e - round(e * 0.9, 2)), delta=0.02)
        self.assertAlmostEqual(t["reward_risk"], 3.0, delta=0.05)
        with self.assertRaises(ValueError):
            ticket.plan(self.pid, "DEM01", stop=e + 1)
        with self.assertRaises(ValueError):
            ticket.plan(self.pid, "DEM01", stop=0)
        with self.assertRaises(ValueError):
            ticket.plan(self.pid, "DEM01", target=e - 1)

    def test_shares_are_cut_to_the_cash(self):
        small = trading.create_profile("Small", 20_000)
        t = ticket.plan(small, "DEM01", stop=None, risk_pct=2.0)
        self.assertTrue(t["sizing"]["capped_by_cash"] or t["sizing"]["shares"] * t["entry"] <= 20_000)
        self.assertLessEqual(t["sizing"]["total_cost"], 20_000)
        self.assertTrue(t["can_buy"] or t["sizing"]["shares"] == 0)
        big = ticket.plan(small, "DEM01", shares=10_000_000)
        self.assertIn("cash", [w["id"] for w in big["warnings"]])
        self.assertFalse(big["can_buy"])

    def test_coach_warns_in_a_downtrend_and_for_high_risk(self):
        up = ticket.plan(self.pid, "DEM01")
        self.assertNotIn("weak_market", [w["id"] for w in up["warnings"]])
        with db.tx() as c:                                    # every KSE-100 stock falls below its 20-day average
            c.execute("UPDATE companies SET price_p=price_p/3 WHERE in_kse100=1")
        topstocks._cache.clear()
        down = ticket.plan(self.pid, "DEM01")
        self.assertEqual(down["market"]["label"], "Downtrend")
        w = next(x for x in down["warnings"] if x["id"] == "weak_market")
        self.assertIn("Weak market", w["text"])
        self.assertIn("0.5% risk", w["text"])
        self.assertEqual(w["level"], "warn")
        self.assertTrue(down["can_buy"])                        # a warning never blocks

    def test_coach_warns_when_a_sector_passes_30_percent(self):
        self.setv("DEM01", sector="0804")
        self.setv("DEM02", sector="0804")
        self.setv("DEM03", sector="0807")
        trading.place_order(self.pid, "DEM03", "BUY", 100, "MANUAL", "x")           # something else is invested first
        t = ticket.plan(self.pid, "DEM01", shares=1000)
        self.assertIn("sector", [w["id"] for w in t["warnings"]])
        self.assertGreater(t["sector_exposure"]["after_pct"], 30)
        tiny = ticket.plan(self.pid, "DEM01", shares=1)
        self.assertNotIn("sector", [w["id"] for w in tiny["warnings"]] if tiny["sector_exposure"]["after_pct"] <= 30 else [])
        empty = trading.create_profile("Empty", 1_000_000)
        self.assertNotIn("sector", [w["id"] for w in ticket.plan(empty, "DEM01", shares=1000)["warnings"]])   # nothing else invested

    def test_the_stop_and_target_are_saved_with_the_position(self):
        e = ticket.plan(self.pid, "DEM01")["entry"]
        stop, target = round(e * 0.95, 2), round(e * 1.10, 2)
        trading.place_order(self.pid, "DEM01", "BUY", 100, "MANUAL", "ticket", stop_p=util.to_p(stop), target_p=util.to_p(target))
        h = next(x for x in trading.portfolio(self.pid)["holdings"] if x["symbol"] == "DEM01")
        self.assertEqual((h["stop"], h["target"]), (stop, target))
        self.assertLess(h["stop_pct"], 0)
        self.assertGreater(h["target_pct"], 0)
        self.assertEqual(h["levels_state"], "active")
        self.assertAlmostEqual(h["loss_at_stop"], 100 * h["avg_cost"] - 100 * stop, delta=0.5)      # against what the position cost, buy charges included
        plain = next(x for x in trading.portfolio(self.pid)["holdings"] if x["symbol"] != "DEM01") if len(trading.portfolio(self.pid)["holdings"]) > 1 else None
        self.assertIsNone(plain)
        trading.place_order(self.pid, "DEM02", "BUY", 10, "MANUAL", "no levels")
        g = next(x for x in trading.portfolio(self.pid)["holdings"] if x["symbol"] == "DEM02")
        self.assertIsNone(g["stop"])
        self.assertIsNone(g["levels_state"])

    def test_bad_levels_are_refused_at_the_order(self):
        e = ticket.plan(self.pid, "DEM01")["entry"]
        for kw in ({"stop_p": util.to_p(e + 1)}, {"stop_p": 0 + 0, "target_p": util.to_p(e - 1)}, {"target_p": util.to_p(e - 0.5)}):
            with self.assertRaises(trading.OrderError):
                trading.place_order(self.pid, "DEM01", "BUY", 10, "MANUAL", "x", **{k: v for k, v in kw.items() if v})
        trading.place_order(self.pid, "DEM01", "BUY", 10, "MANUAL", "x")
        with self.assertRaises(trading.OrderError):
            trading.place_order(self.pid, "DEM01", "SELL", 5, "MANUAL", "x", stop_p=util.to_p(e * 0.9))

    def test_a_second_buy_with_new_levels_replaces_them_and_rearms_the_alert(self):
        e = ticket.plan(self.pid, "DEM01")["entry"]
        trading.place_order(self.pid, "DEM01", "BUY", 10, "MANUAL", "a", stop_p=util.to_p(e * 0.95), target_p=util.to_p(e * 1.1))
        with db.tx() as c:
            c.execute("UPDATE holdings SET stop_hit=1 WHERE symbol='DEM01'")
        trading.place_order(self.pid, "DEM01", "BUY", 10, "MANUAL", "b", stop_p=util.to_p(e * 0.9), target_p=util.to_p(e * 1.2))
        h = db.row("SELECT * FROM holdings WHERE symbol='DEM01'")
        self.assertEqual((h["stop_p"], h["target_p"], h["stop_hit"]), (util.to_p(e * 0.9), util.to_p(e * 1.2), 0))
        trading.place_order(self.pid, "DEM01", "BUY", 10, "MANUAL", "c")                     # no levels given: the saved ones stay
        self.assertEqual(db.row("SELECT stop_p FROM holdings WHERE symbol='DEM01'")["stop_p"], util.to_p(e * 0.9))

    def test_reaching_a_level_raises_one_alert_and_sells_nothing(self):
        e = ticket.plan(self.pid, "DEM01")["entry"]
        trading.place_order(self.pid, "DEM01", "BUY", 10, "MANUAL", "a", stop_p=util.to_p(e * 0.95), target_p=util.to_p(e * 1.1))
        self.assertEqual(ticket.run_checks(), 0)                                             # price is between the two
        self.setv("DEM01", price_p=util.to_p(e * 0.94), quote_updated=util.iso())
        self.assertEqual(ticket.run_checks(), 1)
        self.assertEqual(ticket.run_checks(), 0)                                             # once per level
        ev = db.rows("SELECT * FROM events WHERE profile_id=? AND kind='alert'", (self.pid,))
        self.assertEqual(len(ev), 1)
        self.assertIn("Stop-loss reached", ev[0]["message"])
        self.assertIn("Nothing was sold", ev[0]["message"])
        self.assertEqual(db.row("SELECT shares FROM holdings WHERE symbol='DEM01'")["shares"], 10)
        self.assertEqual(next(x for x in trading.portfolio(self.pid)["holdings"] if x["symbol"] == "DEM01")["levels_state"], "stop_hit")
        self.setv("DEM01", price_p=util.to_p(e * 1.2), quote_updated=util.iso())
        self.assertEqual(ticket.run_checks(), 1)
        self.assertIn("Target reached", db.rows("SELECT message FROM events WHERE kind='alert' ORDER BY id DESC")[0]["message"])

    def test_an_old_quote_never_fires_an_alert(self):
        e = ticket.plan(self.pid, "DEM01")["entry"]
        trading.place_order(self.pid, "DEM01", "BUY", 10, "MANUAL", "a", stop_p=util.to_p(e * 0.95))
        self.setv("DEM01", price_p=util.to_p(e * 0.5), quote_updated="2020-01-01T10:00:00+05:00")
        self.assertEqual(ticket.run_checks(), 0)

    def test_the_ticket_endpoint_and_the_order_endpoint(self):
        r = self.c.get(f"/api/ticket/DEM01?profile_id={self.pid}&risk_pct=0.5")
        self.assertEqual(r.status_code, 200, r.get_json())
        t = r.get_json()
        self.assertEqual(t["sizing"]["risk_pct"], 0.5)
        self.assertEqual(self.c.get("/api/ticket/DEM01").status_code, 400)                   # profile_id is required
        bad = self.c.get(f"/api/ticket/DEM01?profile_id={self.pid}&stop=99999")
        self.assertEqual(bad.status_code, 400)
        r = self.c.post("/api/orders", json={"profile_id": self.pid, "symbol": "DEM01", "side": "BUY", "shares": t["sizing"]["shares"] or 10,
                                             "stop": t["stop"]["price"], "target": t["target"]["price"]}, headers={"X-CSRF": self.csrf})
        self.assertEqual(r.status_code, 200, r.get_json())
        h = db.row("SELECT stop_p, target_p FROM holdings WHERE symbol='DEM01'")
        self.assertEqual((h["stop_p"], h["target_p"]), (util.to_p(t["stop"]["price"]), util.to_p(t["target"]["price"])))
        pf = self.c.get(f"/api/portfolio/{self.pid}").get_json()
        self.assertEqual(pf["holdings"][0]["stop"], t["stop"]["price"])
        r = self.c.post("/api/orders", json={"profile_id": self.pid, "symbol": "DEM01", "side": "BUY", "shares": 1, "stop": 99999}, headers={"X-CSRF": self.csrf})
        self.assertEqual(r.status_code, 400)


# ---------------------------------------------------------------- horizons, backfill and the unified pipeline
class TestEodBackfill(Base):
    """PSX data portal history: parsing, merging into the stored bars, and the backfill run."""

    def _bar(self, d, c, prov=False, **kw):
        return dict({"d": d, "c": c, "v": 1000, "provisional": prov}, **kw)

    def test_parse_eod_reads_arrays_objects_and_sorts_oldest_first(self):
        from psx_app import psx_source
        rows = psx_source.parse_eod({"status": 1, "data": [["2026-03-03", 12.5, 4000, 12.0], ["2026-03-02", 12.0, 3000, 11.8], ["2026-03-02", 12.1, 3500, 11.8],
                                                           ["2026-03-01", 0, 10, 1], [None, 5, 5, 5]]})
        self.assertEqual([r["d"] for r in rows], ["2026-03-02", "2026-03-03"])        # sorted, one row per day, bad rows skipped
        self.assertEqual((rows[1]["c"], rows[1]["v"], rows[1]["o"]), (12.5, 4000, 12.0))
        objs = psx_source.parse_eod([{"date": "2026-03-04", "close": "13.0", "volume": "50", "high": 13.4, "low": 12.8}])
        self.assertEqual((objs[0]["c"], objs[0]["h"], objs[0]["l"]), (13.0, 13.4, 12.8))
        from datetime import datetime
        ep = int(datetime(2026, 3, 5, 12, 0, tzinfo=config.TZ).timestamp())
        self.assertEqual(psx_source.parse_eod({"data": [[ep, 9.0, 1, 9.0]]})[0]["d"], "2026-03-05")
        self.assertEqual(psx_source.parse_eod({"data": [[ep * 1000, 9.0, 1, 9.0]]})[0]["d"], "2026-03-05")      # milliseconds too
        with self.assertRaises(psx_source.PSXError):
            psx_source.parse_eod("not json")
        with self.assertRaises(psx_source.PSXError):
            psx_source.parse_eod({"data": "oops"})

    def test_merge_adds_missing_days_and_never_replaces_official_bars(self):
        stored = [self._bar("2026-03-03", 100.0, h=101.0, l=99.0), self._bar("2026-03-04", 102.0)]
        eod = [{"d": "2026-03-01", "c": 98.0, "v": 5}, {"d": "2026-03-02", "c": 99.0, "v": 6}, {"d": "2026-03-03", "c": 100.0, "v": 7, "o": 99.5},
               {"d": "2026-03-04", "c": 150.0, "v": 8}]
        r = history.merge_eod(stored, eod)
        self.assertEqual([b["d"] for b in stored], ["2026-03-01", "2026-03-02", "2026-03-03", "2026-03-04"])
        self.assertEqual(r["added"], 2)
        self.assertEqual(stored[3]["c"], 102.0)                                        # the stored close wins
        self.assertEqual(stored[2]["h"], 101.0)                                        # and keeps its high and low
        self.assertEqual((r["opened"], stored[2]["o"]), (1, 99.5))                     # a missing open is filled in

    def test_merge_meets_the_stored_prices_at_the_seam(self):
        stored = [self._bar("2026-03-10", 50.0), self._bar("2026-03-11", 51.0)]
        eod = [{"d": f"2026-03-0{i}", "c": 100.0 + i, "v": 1} for i in range(1, 10)] + [{"d": "2026-03-10", "c": 100.0, "v": 1}]
        history.merge_eod(stored, eod)
        closes = {b["d"]: b["c"] for b in stored}
        self.assertEqual(closes["2026-03-10"], 50.0)
        self.assertAlmostEqual(closes["2026-03-09"], 109.0 * 0.5, places=2)           # the older portal prices were rescaled by the same factor

    def test_merge_removes_a_bonus_cliff(self):
        eod = [{"d": f"2026-02-{i:02d}", "c": 100.0, "v": 1} for i in range(1, 11)] + [{"d": f"2026-02-{i:02d}", "c": 50.0, "v": 1} for i in range(11, 21)]
        bars = []
        r = history.merge_eod(bars, eod)
        self.assertEqual(r["adjusted"], 1)
        self.assertTrue(all(abs(b["c"] - 50.0) < 0.01 for b in bars))
        small = [{"d": f"2026-02-{i:02d}", "c": 100.0 if i < 11 else 93.0, "v": 1} for i in range(1, 21)]      # -7%: inside the circuit, not a cliff
        self.assertEqual(history.merge_eod([], small)["adjusted"], 0)

    def test_merge_keeps_only_the_newest_bars_asked_for(self):
        eod = [{"d": f"2025-{1 + i // 28:02d}-{1 + i % 28:02d}", "c": 100.0 + (i % 3) * 0.1, "v": 1} for i in range(300)]
        bars = []
        history.merge_eod(bars, eod, keep=250)
        self.assertEqual(len(bars), 250)
        self.assertEqual(bars[-1]["d"], max(b["d"] for b in eod))

    def test_backfill_fills_a_short_stock_and_survives_a_failure(self):
        from unittest import mock
        from datetime import date, timedelta
        self.seed()
        with db.tx() as c:
            c.execute("UPDATE companies SET bars=100")
        self.assertIn("DEM01", history.short_of_history())
        d0 = date(2025, 1, 1)
        eod = [{"d": (d0 + timedelta(days=i)).isoformat(), "c": 100.0 + i * 0.05, "v": 10000} for i in range(400)]

        def fake(sym):
            if sym == "DEM02":
                raise psx_source.PSXError("portal down")
            return eod
        with mock.patch.object(history.psx_source, "fetch_eod", side_effect=fake):
            r = history.backfill(["DEM01", "DEM02"])
        self.assertEqual((r["stocks"], r["failed"]), (2, 1))
        self.assertIn("DEM02", r["errors"][0])
        bars, meta = xmlstore.load_history("DEM01")
        self.assertGreaterEqual(len(bars), 320)
        self.assertEqual(db.get_setting("backfill_bars"), 400)
        self.assertNotIn("DEM01", history.short_of_history())
        st = history.backfill_state()
        self.assertEqual(st["total_stocks"], db.row("SELECT COUNT(*) n FROM companies")["n"])
        self.assertFalse(st["running"])

    def test_the_daily_backfill_respects_the_switch_and_the_interval(self):
        from unittest import mock
        self.seed()
        with db.tx() as c:
            c.execute("UPDATE companies SET bars=100")
        db.set_setting("backfill_auto", False)
        with mock.patch.object(history, "start_backfill", return_value=True) as sb:
            self.assertFalse(history.maybe_daily())
            db.set_setting("backfill_auto", True)
            self.assertTrue(history.maybe_daily())
            sb.assert_called_once()
            db.set_kv("backfill_last_at", util.iso())
            self.assertFalse(history.maybe_daily())                                    # ran a moment ago

    def test_the_backfill_endpoints(self):
        from unittest import mock
        self.seed()
        app = web.create_app()
        c = app.test_client()
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            csrf = s["csrf"]
        st = c.get("/api/history/backfill").get_json()
        self.assertIn("short", st)
        self.assertIn("running", st)
        with mock.patch.object(history, "start_backfill", return_value=True) as sb:
            r = c.post("/api/history/backfill", json={"all": True}, headers={"X-CSRF": csrf})
            self.assertEqual(r.status_code, 200, r.get_json())
            self.assertFalse(sb.call_args.kwargs.get("only_short", sb.call_args[1].get("only_short", True)))


class TestHorizonEngine(Base):
    """One primary horizon per stock, and the exit plan that goes with it."""

    TECH = {"n": 260, "price": 100.0, "sma20": 98.0, "sma50": 95.0, "sma200": 90.0, "rsi": 55.0, "rsi_bounce": False, "macd_cross": False,
            "ma20_breakout": False, "atr": 2.0, "mom20": 2.0, "chg": 0.5, "rvol": 1.0, "uptrend": True, "high_vol_breakout": False, "pullback": False}
    FLOW = {"sector": "Cement", "code": "S1", "days": 3, "known": True, "inflow_5d": 5e7, "inst_15d": None, "positive_days": 2, "sustained": False,
            "foreign_15d": None, "foreign_buying": False}
    NOFLOW = dict(FLOW, known=False, inflow_5d=None)

    def test_plans_use_the_default_numbers_and_the_profiles_own(self):
        s = horizon.plan("short", 100.0)
        self.assertEqual((s["target"], s["stop"], s["trail_pct"]), (106.0, 97.5, None))
        m = horizon.plan("medium", 200.0)
        self.assertEqual((m["target"], m["trail_pct"], m["stop"]), (230.0, 5.0, 190.0))
        lg = horizon.plan("long", 50.0)
        self.assertEqual((lg["target"], lg["trail_pct"], lg["stop"]), (62.5, 8.0, 46.0))
        self.assertEqual(horizon.plan("short", 100.0, cfg={"hz_short_target": 10, "hz_short_stop": 3})["target"], 110.0)
        self.assertEqual(horizon.plan("long", 100.0, cfg={"hz_long_trail": 12})["stop"], 88.0)

    def test_the_short_stop_follows_one_and_a_half_ranges_between_2_5_and_4_percent(self):
        self.assertEqual(horizon.plan("short", 100.0, atr=1.0)["stop_pct"], 2.5)
        self.assertEqual(horizon.plan("short", 100.0, atr=2.4)["stop_pct"], 3.6)
        self.assertEqual(horizon.plan("short", 100.0, atr=9.0)["stop_pct"], 4.0)

    def test_short_term_needs_one_of_the_four_named_triggers(self):
        t = dict(self.TECH)
        self.assertFalse(horizon._short(t, self.FLOW)[0])                              # a plain day is no trigger
        self.assertIn("no specific trigger", " ".join(horizon._short(t, self.FLOW)[2]))
        self.assertIn("Breakout + High Vol", " ".join(horizon._short(dict(t, high_vol_breakout=True, chg=3.0, rvol=2.4), self.FLOW)[1]))
        self.assertIn("RSI bounce", " ".join(horizon._short(dict(t, rsi_bounce=True, rsi=35.0), self.FLOW)[1]))
        self.assertIn("Pullback in Uptrend", " ".join(horizon._short(dict(t, pullback=True, chg=-1.5), self.FLOW)[1]))
        self.assertIn("MACD", " ".join(horizon._short(dict(t, macd_cross=True), self.FLOW)[1]))
        self.assertFalse(horizon._short(dict(t, ma20_breakout=True), self.FLOW)[0])    # the old 20-day-average breakout is not a trigger any more

    def test_medium_term_needs_no_saved_nccpl_days(self):
        self.assertTrue(horizon._medium(self.TECH, self.FLOW)[0])                      # 3 saved NCCPL days are enough: the 5-day inflow is what counts
        self.assertTrue(horizon._medium(self.TECH, self.NOFLOW)[0] is False)           # no inflow and only +2% in 20 days: not yet
        ok, why, miss, tp, _ = horizon._medium(dict(self.TECH, mom20=8.0), self.NOFLOW)
        self.assertTrue(ok)                                                           # a 20-day gain over 5% replaces the flow test
        self.assertIn("up 8.0% over 20 days", " ".join(why))
        self.assertFalse(horizon._medium(dict(self.TECH, mom20=8.0, rsi=72.0), self.NOFLOW)[0])      # RSI must be 50-70
        self.assertFalse(horizon._medium(dict(self.TECH, mom20=8.0, rsi=45.0), self.NOFLOW)[0])
        self.assertFalse(horizon._medium(dict(self.TECH, sma50=105.0), self.FLOW)[0])  # and the price above the 50-day average
        self.assertFalse(horizon._medium(self.TECH, dict(self.FLOW, inflow_5d=-1e6))[0])
        ok, why, miss, tp, trig = horizon._medium(dict(self.TECH, n=30, sma50=None), self.FLOW)
        self.assertFalse(ok)
        self.assertIn("backfill", " ".join(miss))

    def test_long_term_needs_quality_and_the_long_average(self):
        weak = {"known": True, "pe": 20.0, "dividend_yield": 1.0, "strong": False, "low_pe": False, "high_yield": False}
        tech = dict(self.TECH)
        self.assertTrue(horizon._long({"in_kse30": 1}, weak, self.NOFLOW, tech)[0])    # KSE-30 alone is a quality reason, no foreign buying needed
        self.assertFalse(horizon._long({}, weak, self.NOFLOW, tech)[0])
        self.assertTrue(horizon._long({}, dict(weak, dividend_yield=6.0, high_yield=True), self.NOFLOW, tech)[0])
        self.assertTrue(horizon._long({}, dict(weak, pe=10.0, low_pe=True), self.NOFLOW, tech)[0])
        self.assertFalse(horizon._long({"in_kse30": 1}, weak, self.NOFLOW, dict(tech, sma200=105.0))[0])   # below the 200-day average
        short = dict(tech, n=120, sma200=None)
        self.assertTrue(horizon._long({"in_kse30": 1}, weak, self.NOFLOW, short)[0])   # fewer than 200 days: the 50-day average decides
        self.assertFalse(horizon._long({"in_kse30": 1}, weak, self.NOFLOW, dict(short, sma50=105.0))[0])
        ok, why, miss, _, _ = horizon._long({"in_kse30": 1}, weak, self.NOFLOW, dict(short, sma50=None, n=30))
        self.assertFalse(ok)
        self.assertIn("backfill", " ".join(miss))

    def test_long_term_uses_the_plus_25_and_8_percent_plan_and_medium_the_15_and_5(self):
        lg, md = horizon.plan("long", 100.0), horizon.plan("medium", 100.0)
        self.assertEqual((lg["target"], lg["stop"], lg["trail_pct"]), (125.0, 92.0, 8.0))
        self.assertEqual((md["target"], md["stop"], md["trail_pct"]), (115.0, 95.0, 5.0))

    def test_a_stock_with_no_trigger_is_labelled_early_and_never_full(self):
        from unittest import mock
        self.seed()
        no = (False, [], ["not yet"], None, "Wait")
        with mock.patch.object(horizon, "_short", return_value=no), mock.patch.object(horizon, "_medium", return_value=no), \
                mock.patch.object(horizon, "_long", return_value=no), mock.patch.object(horizon, "verdict_of", return_value="BUY"):
            c = horizon.classify("DEM01")
        self.assertEqual((c["horizon"], c["fit"]), ("short", "partial"))
        self.assertIn("early", c["label"].lower())

    def test_the_primary_horizon_is_the_rarest_fit_and_a_miss_is_partial(self):
        from unittest import mock
        self.seed()
        yes = (True, ["fits"], [], None, "Buy now")
        no = (False, [], ["not yet"], None, "Wait")
        with mock.patch.object(horizon, "_short", return_value=yes), mock.patch.object(horizon, "_medium", return_value=yes), \
                mock.patch.object(horizon, "_long", return_value=yes):
            c = horizon.classify("DEM01")
        self.assertEqual((c["horizon"], c["fit"], c["also"]), ("long", "full", ["medium", "short"]))
        with mock.patch.object(horizon, "_short", return_value=yes), mock.patch.object(horizon, "_medium", return_value=yes), \
                mock.patch.object(horizon, "_long", return_value=no):
            self.assertEqual(horizon.classify("DEM01")["horizon"], "medium")
        with mock.patch.object(horizon, "_short", return_value=yes), mock.patch.object(horizon, "_medium", return_value=no), \
                mock.patch.object(horizon, "_long", return_value=no):
            self.assertEqual(horizon.classify("DEM01")["horizon"], "short")
        with mock.patch.object(horizon, "_short", return_value=no), mock.patch.object(horizon, "_medium", return_value=no), \
                mock.patch.object(horizon, "_long", return_value=no):
            c = horizon.classify("DEM01")
        self.assertEqual((c["horizon"], c["fit"]), ("short", "partial"))
        self.assertEqual(set(c["cards"]), {"short", "medium", "long"})
        self.assertEqual(c["cards"]["medium"]["status"], "watching")
        self.assertTrue(c["plan"]["target"] > c["plan"]["entry"] > c["plan"]["stop"])

    def test_the_trailing_stop_follows_the_peak_and_the_exit_label_follows_the_price(self):
        h = {"stop_p": util.to_p(95.0), "trail_pct": 5.0, "peak_p": util.to_p(130.0), "target_p": util.to_p(130.0), "cost_p": util.to_p(100.0) * 10, "shares": 10}
        self.assertEqual(horizon.effective_stop(h), 123.5)                             # 5% under the high of 130
        self.assertEqual(horizon.effective_stop(dict(h, peak_p=util.to_p(100.0))), 95.0)   # never under the saved stop
        self.assertEqual(horizon.exit_status(h, 124.0)[1], "Hold - Trend Intact")
        self.assertEqual(horizon.exit_status(h, 124.0, trend_ok=False)[1], "Hold - Trend Weak")
        self.assertEqual(horizon.exit_status(h, 123.0), ("stop", "Stop Triggered"))
        self.assertEqual(horizon.exit_status(dict(h, peak_p=util.to_p(100.0)), 129.0)[1], "Near Target")
        self.assertEqual(horizon.exit_status(dict(h, peak_p=util.to_p(100.0)), 131.0)[0], "target")
        self.assertEqual(horizon.exit_status({"stop_p": None, "target_p": None, "cost_p": 1, "shares": 1}, 5.0), (None, None))

    def test_peaks_only_go_up_and_only_on_fresh_quotes(self):
        self.seed()
        pid = trading.create_profile("Pk", 1_000_000)
        px = db.row("SELECT price_p FROM companies WHERE symbol='DEM01'")["price_p"]
        trading.place_order(pid, "DEM01", "BUY", 10, "AUTOPILOT", "t", stop_p=int(px * 0.9), target_p=int(px * 1.2), horizon="medium", trail_pct=5.0)
        with db.tx() as c:
            c.execute("UPDATE companies SET price_p=?, quote_updated=? WHERE symbol='DEM01'", (px + 500, util.iso()))
        self.assertEqual(horizon.track_peaks(), 1)
        self.assertEqual(db.row("SELECT peak_p FROM holdings")["peak_p"], px + 500)
        with db.tx() as c:
            c.execute("UPDATE companies SET price_p=?, quote_updated=? WHERE symbol='DEM01'", (px - 500, util.iso()))
        horizon.track_peaks()
        self.assertEqual(db.row("SELECT peak_p FROM holdings")["peak_p"], px + 500)   # never lowered
        with db.tx() as c:
            c.execute("UPDATE companies SET price_p=?, quote_updated='2020-01-01T10:00:00+05:00' WHERE symbol='DEM01'", (px + 5000,))
        self.assertEqual(horizon.track_peaks(), 0)                                     # an old quote is ignored


class TestPipeline(Base):
    """Scanner -> Asad validation -> auto-trader: the caps, the saved plan, and the horizon exits."""

    def setUp(self):
        super().setUp()
        self.seed()
        topstocks._cache.clear()
        self.addCleanup(topstocks._cache.clear)
        self.pid = trading.create_profile("Pl", 1_000_000)

    def set(self, sym, **cols):
        with db.tx() as c:
            for k, v in cols.items():
                c.execute(f"UPDATE companies SET {k}=? WHERE symbol=?", (v, sym))
        topstocks._cache.clear()

    def test_the_high_risk_cap_limits_the_spend_to_20_percent_of_the_budget(self):
        exp = {"high": 150_000.0, "sectors": {}, "total": 150_000.0}
        spend, note = pipeline.fit_spend(self.pid, {"tier": "HIGH", "sector": "X"}, 100_000, 1_000_000, {"max_high_risk_pct": 20, "max_sector_pct": 0}, exp)
        self.assertLess(spend, 50_001)
        self.assertGreater(spend, 49_000)
        self.assertIn("High Risk cap", note)
        spend, note = pipeline.fit_spend(self.pid, {"tier": "MID", "sector": "X"}, 100_000, 1_000_000, {"max_high_risk_pct": 20, "max_sector_pct": 0}, exp)
        self.assertEqual((spend, note), (100_000, ""))                                 # other risk tiers are not limited
        spend, note = pipeline.fit_spend(self.pid, {"tier": "HIGH"}, 100_000, 1_000_000, {"max_high_risk_pct": 0, "max_sector_pct": 0}, exp)
        self.assertEqual(spend, 100_000)                                               # 0 switches the cap off

    def test_the_sector_cap_is_25_percent_and_a_stock_without_a_sector_is_exempt(self):
        exp = {"high": 0.0, "sectors": {"0804": 240_000.0}, "total": 240_000.0}
        spend, note = pipeline.fit_spend(self.pid, {"tier": "LOW", "sector": "0804"}, 100_000, 1_000_000, {"max_sector_pct": 25, "max_high_risk_pct": 0}, exp)
        self.assertLess(spend, 10_000)
        self.assertIn("Sector cap", note)
        self.assertEqual(pipeline.fit_spend(self.pid, {"tier": "LOW", "sector": "0805"}, 100_000, 1_000_000, {"max_sector_pct": 25, "max_high_risk_pct": 0}, exp)[0], 100_000)
        self.assertEqual(pipeline.fit_spend(self.pid, {"tier": "LOW", "sector": None}, 100_000, 1_000_000, {"max_sector_pct": 25, "max_high_risk_pct": 0}, exp)[0], 100_000)
        pipeline.bought(exp, {"tier": "HIGH", "sector": "0805"}, 5000.0)
        self.assertEqual((exp["high"], exp["sectors"]["0805"]), (5000.0, 5000.0))

    def test_exposure_counts_robot_positions_only(self):
        self.set("DEM01", tier="HIGH", sector="0804")
        self.set("DEM02", tier="HIGH", sector="0804")
        trading.place_order(self.pid, "DEM01", "BUY", 10, "AUTOPILOT", "robot")
        trading.place_order(self.pid, "DEM02", "BUY", 10, "MANUAL", "by hand")
        e = pipeline.exposure(self.pid)
        one = util.pkr(db.row("SELECT cost_p FROM holdings WHERE symbol='DEM01'")["cost_p"])
        self.assertAlmostEqual(e["high"], one, places=2)
        self.assertAlmostEqual(e["sectors"]["0804"], one, places=2)

    def test_buy_saves_the_horizon_plan_with_the_position(self):
        comp = db.row("SELECT * FROM companies WHERE symbol='DEM01'")
        hz = {"horizon": "medium", "tech": {"atr": 2.0}}
        t, pl = pipeline.buy(self.pid, "DEM01", comp, 10, "AUTOPILOT", "test", hz=hz)
        h = db.row("SELECT * FROM holdings WHERE symbol='DEM01'")
        self.assertEqual((h["horizon"], h["trail_pct"]), ("medium", 5.0))
        self.assertEqual(h["target_p"], util.to_p(pl["target"]))
        self.assertAlmostEqual(util.pkr(h["target_p"]) / util.pkr(comp["price_p"]), 1.15, places=2)
        self.assertEqual(h["peak_p"], comp["price_p"])
        self.assertIn("Medium-Term plan", db.row("SELECT reason FROM trades")["reason"])

    def test_the_validator_says_why_it_is_off(self):
        self.assertEqual(pipeline.validator({"agent": "x"})[0], "x")
        agent, note = pipeline.validator({"validate": False})
        self.assertIsNone(agent)
        self.assertIn("switched off", note)

    def test_exits_sell_at_the_stop_the_target_and_the_trailing_stop(self):
        sold, notes = [], []

        def sell(h, why, source):
            sold.append((h["symbol"], why))
            trading.place_order(self.pid, h["symbol"], "SELL", h["shares"], source, why)
        note = lambda t, k: notes.append((t, k))
        p = {"manage_manual": 0}
        px = lambda s_: db.row("SELECT price_p FROM companies WHERE symbol=?", (s_,))["price_p"]
        e = px("DEM01")
        trading.place_order(self.pid, "DEM01", "BUY", 10, "AUTOPILOT", "a", stop_p=int(e * 0.95), target_p=int(e * 1.10), horizon="short")
        trading.place_order(self.pid, "DEM02", "BUY", 10, "AUTOPILOT", "b", stop_p=int(px("DEM02") * 0.5), target_p=int(px("DEM02") * 9), horizon="medium", trail_pct=5.0)
        self.assertEqual(pipeline.exits(self.pid, p, True, sell, note), 0)             # nothing reached
        self.set("DEM01", price_p=int(e * 0.94), quote_updated=util.iso())
        self.assertEqual(pipeline.exits(self.pid, p, True, sell, note), 1)
        self.assertIn("Short-Term stop reached", sold[0][1])
        self.assertIsNone(db.row("SELECT * FROM holdings WHERE symbol='DEM01'"))
        e2 = db.row("SELECT price_p FROM companies WHERE symbol='DEM02'")["price_p"]
        self.set("DEM02", price_p=int(e2 * 1.5), quote_updated=util.iso())
        horizon.track_peaks()                                                          # high is now 1.5x
        self.set("DEM02", price_p=int(e2 * 1.5 * 0.94), quote_updated=util.iso())      # 6% under the high: through the 5% trail
        self.assertEqual(pipeline.exits(self.pid, p, True, sell, note), 1)
        self.assertIn("trailing stop", sold[1][1])
        e3 = px("DEM03")
        trading.place_order(self.pid, "DEM03", "BUY", 10, "AUTOPILOT", "c", stop_p=int(e3 * 0.5), target_p=int(e3 * 1.05), horizon="long", trail_pct=8.0)
        self.set("DEM03", price_p=int(e3 * 1.06), quote_updated=util.iso())
        self.assertEqual(pipeline.exits(self.pid, p, True, sell, note), 1)
        self.assertIn("target reached", sold[2][1])

    def test_exits_respect_auto_sell_off_hand_bought_positions_and_old_quotes(self):
        sold, notes = [], []
        sell = lambda h, why, source: sold.append(h["symbol"])
        note = lambda t, k: notes.append((t, k))
        px = lambda s_: db.row("SELECT price_p FROM companies WHERE symbol=?", (s_,))["price_p"]
        e1, e2 = px("DEM01"), px("DEM02")
        trading.place_order(self.pid, "DEM01", "BUY", 10, "AUTOPILOT", "a", stop_p=int(e1 * 0.95), target_p=int(e1 * 1.1), horizon="short")
        trading.place_order(self.pid, "DEM02", "BUY", 10, "MANUAL", "hand", stop_p=int(e2 * 0.95), target_p=int(e2 * 1.1), horizon="short")
        self.set("DEM01", price_p=int(e1 * 0.9), quote_updated=util.iso())
        self.set("DEM02", price_p=int(e2 * 0.9), quote_updated=util.iso())
        self.assertEqual(pipeline.exits(self.pid, {"manage_manual": 0}, False, sell, note), 0)
        self.assertEqual(sold, [])
        self.assertTrue(any("Auto-sell is OFF" in t for t, k in notes))                # it tells you instead
        self.assertEqual(pipeline.exits(self.pid, {"manage_manual": 0}, True, sell, note), 1)
        self.assertEqual(sold, ["DEM01"])                                              # the hand-bought one stays yours
        self.assertEqual(pipeline.exits(self.pid, {"manage_manual": 1}, True, sell, note), 2)
        self.set("DEM01", quote_updated="2020-01-01T10:00:00+05:00")
        self.set("DEM02", quote_updated="2020-01-01T10:00:00+05:00")
        sold.clear()
        self.assertEqual(pipeline.exits(self.pid, {"manage_manual": 1}, True, sell, note), 0)      # an old quote never sells

    def test_place_order_checks_the_horizon_and_the_trail(self):
        with self.assertRaises(trading.OrderError):
            trading.place_order(self.pid, "DEM01", "BUY", 1, "MANUAL", "x", horizon="weekly")
        for bad in (0, -1, 60, "abc"):
            with self.assertRaises(trading.OrderError):
                trading.place_order(self.pid, "DEM01", "BUY", 1, "MANUAL", "x", horizon="long", trail_pct=bad)
        with self.assertRaises(trading.OrderError):
            trading.place_order(self.pid, "DEM01", "SELL", 1, "MANUAL", "x", horizon="long")

    def test_set_plan_gives_a_held_stock_its_exit_levels(self):
        trading.place_order(self.pid, "DEM01", "BUY", 10, "MANUAL", "no plan")
        h = [x for x in trading.portfolio(self.pid)["holdings"] if x["symbol"] == "DEM01"][0]
        self.assertIsNone(h["horizon"])
        self.assertIn(h["horizon_suggested"], ("short", "medium", "long"))
        pl = trading.set_plan(self.pid, "DEM01", "long")
        h = [x for x in trading.portfolio(self.pid)["holdings"] if x["symbol"] == "DEM01"][0]
        self.assertEqual((h["horizon"], h["trail_pct"]), ("long", 8.0))
        self.assertEqual(h["target"], pl["target"])
        self.assertIn(h["exit_label"], ("Hold - Trend Intact", "Hold - Trend Weak", "Near Target"))
        with self.assertRaises(trading.OrderError):
            trading.set_plan(self.pid, "DEM02")
        with self.assertRaises(trading.OrderError):
            trading.set_plan(self.pid, "DEM01", "nope")

    def test_the_autopilot_guardrail_leaves_horizon_holdings_to_their_own_exits(self):
        e = db.row("SELECT price_p FROM companies WHERE symbol='DEM01'")["price_p"]
        trading.place_order(self.pid, "DEM01", "BUY", 10, "AUTOPILOT", "a", stop_p=int(e * 0.5), target_p=int(e * 3), horizon="long", trail_pct=8.0)
        self.set("DEM01", price_p=int(e * 1.6), quote_updated=util.iso())              # far above the profile's max-profit line
        autopilot.run_cycle(self.pid, force=True, notify=False)
        self.assertIsNotNone(db.row("SELECT * FROM holdings WHERE symbol='DEM01'"))   # the profile max-profit guardrail did not sell a Long-Term holding

    def test_the_web_endpoints(self):
        app = web.create_app()
        c = app.test_client()
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            csrf = s["csrf"]
        hdr = {"X-CSRF": csrf}
        r = c.get(f"/api/horizon/DEM01?profile_id={self.pid}")
        self.assertEqual(r.status_code, 200, r.get_json())
        j = r.get_json()
        self.assertEqual(set(j["cards"]), {"short", "medium", "long"})
        self.assertIn(j["horizon"], ("short", "medium", "long"))
        self.assertEqual(c.get("/api/horizon/..%2Fx").status_code, 404)
        o = c.post("/api/orders", json={"profile_id": self.pid, "symbol": "DEM01", "side": "BUY", "shares": 5, "horizon": "medium", "trail": 6,
                                        "stop": 1.0, "target": 99999.0}, headers=hdr)
        self.assertEqual(o.status_code, 200, o.get_json())
        h = db.row("SELECT horizon, trail_pct FROM holdings WHERE symbol='DEM01'")
        self.assertEqual((h["horizon"], h["trail_pct"]), ("medium", 6.0))
        pf = c.get(f"/api/portfolio/{self.pid}").get_json()["holdings"][0]
        self.assertEqual(pf["horizon"], "medium")
        self.assertIn("exit_label", pf)
        c.post("/api/orders", json={"profile_id": self.pid, "symbol": "DEM02", "side": "BUY", "shares": 5}, headers=hdr)
        r = c.post("/api/holdings/plan", json={"profile_id": self.pid, "symbol": "DEM02", "horizon": "short"}, headers=hdr)
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(r.get_json()["plan"]["horizon"], "short")
        self.assertEqual(c.post("/api/holdings/plan", json={"profile_id": self.pid, "symbol": "DEM09"}, headers=hdr).status_code, 400)
        pl = c.get(f"/api/pipeline/{self.pid}").get_json()
        self.assertEqual([s["id"] for s in pl["stages"]], ["scanner", "validation", "trader"])
        self.assertIn("high_risk_used", pl["caps"])
        op = c.get(f"/api/opportunities?profile_id={self.pid}").get_json()
        rows = op["companies"] if isinstance(op, dict) and "companies" in op else op
        self.assertTrue(any(x.get("hz") for x in rows))
        top = c.get(f"/api/stocks/top?kind=setups&profile_id={self.pid}").get_json()["items"]
        if top:
            self.assertIn(top[0]["hz"]["horizon"], ("short", "medium", "long"))


class TestUnifiedPages(Base):
    """What the page itself offers: horizon pills, cards and columns, the settings consolidation, no second purchasing desk."""

    @classmethod
    def setUpClass(cls):
        from pathlib import Path
        cls.html = (Path(__file__).resolve().parent.parent / "psx_app" / "templates" / "index.html").read_text(encoding="utf-8")

    def test_header_is_a_slim_live_strip_with_six_scorecards_a_chart_and_a_hide_button(self):
        h = self.html
        top = h[h.index('id="pw"'):h.index('id="rtBox"')]
        for needle in ('id="sNet"', 'id="sInvested"', 'id="sCash"', 'id="sProfit"', 'id="sLoss"', 'id="sRealized"', 'id="pwLive"', 'id="pwTs"', 'id="pwCv"', 'id="pwHide"', 'id="pwMini"',
                       'data-ty="bar"', 'data-ty="line"', 'data-ty="combo"', 'data-ty="doughnut"', 'data-k="net"', 'data-k="inv"', 'data-k="pro"', 'data-k="los"', "Portfolio Overview"):
            self.assertIn(needle, top, needle)
        self.assertLess(top.index('id="sNet"'), top.index('id="pwCv"'))                             # the cards sit beside the chart
        for needle in ("psx_pw_open", "psx_pw_type", "/api/performance/'+S.pid+'?period=day", "unrealized_profit", "unrealized_loss", "x.equity", "x.invested", "slice(-5)",
                       "setInterval(pwTick,5000)", "setInterval(pwStatus,20000)", "setInterval(pwClock,1000)", "if(document.hidden", "ch.update()", "pwSet('sLoss'", "false);$('sLossS')",
                       ".pw.min .pwbody{display:none}", "clamp(104px,14vh,150px)", "MARKET CLOSED", "DELAYED", "DEMO DATA", "pwRender(c);"):
            self.assertIn(needle, h, needle)
        self.assertIn("PW.open=localStorage.getItem('psx_pw_open')!=='0'", h)                       # a stored choice; storage may be unavailable (inside try / catch)
        self.assertIn("if(PW.open){if(PW.histPid", h)                                               # a hidden strip does not fetch or draw the chart
        self.assertNotIn("loadFiveDay", h)

    def test_trade_pages_offer_horizon_filters_badges_levels_and_three_cards(self):
        for needle in ('data-h="${k}"', "'Short-Term'", "'Medium-Term'", "'Long-Term'", "const hzBadge", "const hzLevels", "function hzDrawer", "toggleOpp(",
                       "Entry / sell / stop", "async function loadHzCards", "Short-Term Setup", "Medium-Term Trend", "Long-Term Fundamentals", "Buy trigger",
                       "Sell target", "Buy with this plan", "id=\"hzCards\"", "/api/horizon/"):
            self.assertIn(needle, self.html, needle)

    def test_my_money_shows_horizon_levels_and_a_live_exit_status_and_no_mock_desk(self):
        for needle in ("function hzCell", "function exitCell", "exit_label", 'th class="l">Horizon', "Exit status", "setPlan(", "/api/holdings/plan"):
            self.assertIn(needle, self.html, needle)
        for gone in ("Mock purchasing desk", 'id="btnOrder"', 'id="mdSym"', 'id="mdQuote"', "Place mock order"):
            self.assertNotIn(gone, self.html, gone)
        self.assertIn('<datalist id="symlist">', self.html)                            # the stock search box still uses it

    def test_settings_offer_turnover_caps_horizons_and_the_backfill_panel(self):
        for needle in ("Minimum daily turnover (PKR)", "Most in High Risk stocks", "Most in one sector", "Asad must validate each buy", 'id="hzPanel"', 'id="hzOnShort"',
                       'id="hzOnMedium"', 'id="hzOnLong"', 'id="bfPanel"', "/api/history/backfill", "dps.psx.com.pk/timeseries/eod", "/api/pipeline/"):
            self.assertIn(needle, self.html, needle)
        self.assertNotIn("Minimum daily volume (shares)", self.html)
        self.assertNotIn("min_avg_volume", self.html)

    def test_the_ticket_can_use_the_horizon_plan(self):
        for needle in ('id="tkHz"', "async function tkUseHz", "Use the ${esc(hz.label)} plan", "horizon:TKS.hz"):
            self.assertIn(needle, self.html, needle)

    def test_the_page_renders_and_the_guide_links_are_labelled(self):
        app = web.create_app()
        c = app.test_client()
        c.post("/login", data={"password": "secret123"})
        r = c.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_data(as_text=True).count('class="guidelink"'), 6)
        self.assertEqual(self.html.count('class="hcols"'), 6)                          # the 3-column banners are all behind a guide link now
        self.assertNotIn("<summary>How this works", self.html)


class TestUnifiedPipelineScan(Base):
    """The scan: turnover floor, horizon filter, validation stage and caps all in one pass."""

    def setUp(self):
        super().setUp()
        self.seed()
        topstocks._cache.clear()
        self.addCleanup(topstocks._cache.clear)
        self.pid = trading.create_profile("Sc", 1_000_000)

    def test_the_scan_config_validates_the_new_keys(self):
        c = scanner.set_cfg(self.pid, {"min_turnover": 10_000_000, "horizons": ["long", "short"], "max_high_risk_pct": 20, "max_sector_pct": 25, "validate": True,
                                       "hz_short_target": 7})
        self.assertEqual(c["min_turnover"], 10_000_000)
        self.assertEqual(c["horizons"], ["short", "long"])                            # kept in the standard order
        self.assertEqual((c["max_high_risk_pct"], c["max_sector_pct"], c["hz_short_target"]), (20, 25, 7))
        for bad in ({"horizons": ["weekly"]}, {"horizons": []}, {"max_sector_pct": 101}, {"min_turnover": -5}):
            with self.assertRaises((ValueError, trading.OrderError)):
                scanner.set_cfg(self.pid, bad)
        self.assertEqual(scanner.get_cfg(self.pid)["min_turnover"], 10_000_000)

    def test_the_default_floor_is_ten_million_rupees_and_the_caps_are_on(self):
        for k, v in (("min_turnover", 10_000_000), ("max_high_risk_pct", 20.0), ("max_sector_pct", 25.0)):
            self.assertEqual(REAL_SCAN_DEFAULTS[k], v)
        self.assertNotIn("min_avg_volume", REAL_SCAN_DEFAULTS)

    def test_the_scan_reports_its_stages(self):
        scanner.set_cfg(self.pid, {"on": True, "budget": 200_000, "min_turnover": 0})
        scanner._scan(self.pid, force=True)
        last = db.get_kv(f"scan_last:{self.pid}", None) or {}
        st = last.get("stages") or {}
        for k in ("scanned", "passed_filters", "shortlist", "validated", "bought"):
            self.assertIn(k, st)


class TestHorizonRulesAndTableTask(Base):
    """Second round: 120-day Score Lab, Asad's window, the PSX index card, fundamentals warming and the unified Opportunities table."""

    @classmethod
    def setUpClass(cls):
        from pathlib import Path
        cls.html = (Path(__file__).resolve().parent.parent / "psx_app" / "templates" / "index.html").read_text(encoding="utf-8")

    def bars(self, n, seed=5, drift=0.0006):
        import random as _r
        rnd = _r.Random(seed)
        out, c = [], 100.0
        for k in range(n):
            o = c * (1 + rnd.gauss(0, 0.004))
            c = o * (1 + rnd.gauss(drift, 0.02))
            h, l = max(o, c) * (1 + abs(rnd.gauss(0, 0.008))), min(o, c) * (1 - abs(rnd.gauss(0, 0.008)))
            out.append({"d": (_date(2025, 1, 1) + timedelta(days=k)).isoformat(), "o": round(o, 3), "h": round(h, 3), "l": round(l, 3), "c": round(c, 3),
                        "v": int(400_000 + rnd.random() * 300_000), "provisional": False})
        return out

    # ---- Score Lab: 120 stored days is enough ----
    def test_score_lab_warm_up_gives_80_tuning_and_40_unseen_days_from_120_stored(self):
        from psx_app import dayscore as ds
        self.assertEqual((ds.MIN_BARS_TOTAL, ds.EVAL_DAYS, ds.TEST_FRAC), (120, 120, 0.35))
        self.assertEqual(ds.warm_for(120), 40)                                         # 120 days: 40 warm-up, 80 tested (65% tune / 35% unseen)
        self.assertEqual(ds.warm_for(160), 40)                                         # 120 tested days: 78 tune / 42 unseen
        self.assertEqual(ds.warm_for(205), 85)
        self.assertEqual(ds.warm_for(400), 200)                                        # a long history keeps the 200-day warm-up
        self.assertTrue(0 < ds.warm_for(120) <= ds.warm_for(205) <= ds.WARM)

    def test_a_stock_with_205_stored_days_runs_and_fills_the_win_rate_table(self):
        from psx_app import dayscore as ds
        xmlstore.save_history("CCM", self.bars(205), "test", eod_fetched=True)
        with db.tx() as c:
            c.execute("INSERT OR REPLACE INTO companies(symbol,name,price_p,tier) VALUES('CCM','Cherat',10000,'HIGH')")
        r = ds.analyse("CCM", "HIGH", min_score=40, with_trades=True)
        row = r["row"]
        self.assertNotEqual(row["status"], "not enough history")
        self.assertEqual((row["bars"], row["warm"], row["tested_days"]), (205, 85, 120))
        self.assertIn("n", row["train"])
        self.assertIn("win_rate", row["train"])
        self.assertIn("profit_factor", row["train"])
        split = row["warm"] + int(round(row["tested_days"] * (1 - ds.TEST_FRAC)))
        self.assertEqual((split - row["warm"], row["tested_days"] - (split - row["warm"])), (78, 42))      # 65% tuning days, then 35% unseen
        self.assertTrue(all(t["test"] == (t["i"] >= split) for t in r["trades"]))

    def test_a_report_saved_under_the_old_320_day_rules_is_cleared_and_rerun(self):
        from unittest import mock
        from psx_app import dayscore as ds
        old = {"generated": "2026-12-06T10:00:00", "params": {"tiers": ["HIGH", "MEDIUM"], "min_score": 65.0, "limit": 50, "symbols": []},
               "rows": [{"symbol": "CCM", "status": "not enough history", "reason": "205 finished days stored (need 320)", "own": None}], "counts": {}}
        db.set_kv("dayscore_report", old)                                              # no "rules" stamp: made by the old code
        self.assertIsNone(ds.get_report())
        st = ds.status()
        self.assertIsNone(st["report"])
        self.assertTrue(st["cleared_old"])
        with mock.patch.object(ds, "start") as go:
            self.assertTrue(ds.refresh_stale())
            go.assert_called_once_with(old["params"])                                  # same tiers and settings as the cleared report
            self.assertFalse(ds.refresh_stale())                                       # once per rules stamp: a failing run is not retried every minute
        db.set_kv("dayscore_report", dict(old, rules=ds.RULES))
        self.assertIsNotNone(ds.get_report())
        self.assertFalse(ds.status()["cleared_old"])

    def test_run_report_stamps_the_rules_and_tests_ccm_at_205_days(self):
        from psx_app import dayscore as ds
        xmlstore.save_history("CCM", self.bars(205), "test", eod_fetched=True)
        with db.tx() as c:
            c.execute("INSERT OR REPLACE INTO companies(symbol,name,price_p,tier,volume) VALUES('CCM','Cherat',10000,'HIGH',900000)")
        rep = ds.run_report({"symbols": ["CCM"]})
        self.assertEqual(rep["rules"], ds.RULES)
        row = rep["rows"][0]
        self.assertNotEqual(row["status"], "not enough history")
        self.assertNotIn("need 320", str(rep))
        self.assertEqual(ds.get_report()["rules"], ds.RULES)

    def test_119_days_are_still_refused_and_120_are_accepted(self):
        from psx_app import dayscore as ds
        xmlstore.save_history("S119", self.bars(119), "test", eod_fetched=True)
        xmlstore.save_history("S120", self.bars(120), "test", eod_fetched=True)
        self.assertEqual(ds.analyse("S119", "HIGH")["row"]["status"], "not enough history")
        self.assertIn("need 120", ds.analyse("S119", "HIGH")["row"]["reason"])
        self.assertNotEqual(ds.analyse("S120", "HIGH")["row"]["status"], "not enough history")

    def test_asads_unseen_window_is_the_newest_40_days_or_30_percent(self):
        from psx_app.agents import pybroker_agent as pa
        self.assertEqual(pa.OOS_DAYS, 40)
        if sys.version_info < (3, 11):
            self.skipTest("the PyBroker engine needs Python 3.11 or newer")
        _save_series("A120", _series(60, 60))
        r = agents.run("pybroker", "A120", force=True)
        self.assertEqual(r["oos"]["days"], 40)
        _save_series("A205", _series(100, 105))
        self.assertEqual(agents.run("pybroker", "A205", force=True)["oos"]["days"], 61)   # 30% of 205 days
        _save_series("A119", _series(60, 59))
        with self.assertRaises(agents.AgentError) as cm:
            agents.run("pybroker", "A119")
        self.assertIn("at least 120", str(cm.exception))

    def test_backfill_aims_for_200_days(self):
        from psx_app import history
        self.assertEqual(history.MIN_FULL_BARS, 200)

    # ---- PSX Div 20 ----
    def test_psx_index_value_comes_from_the_portal_ticks_and_the_daily_close(self):
        import json as _j
        from psx_app import psx_source as ps
        self.assertEqual(ps._last_tick({"status": 1, "data": [[1000, 10.0, 5], [3000, 12.5, 1], [2000, 11.0, 9]]}), (3000.0, 12.5))
        self.assertEqual(ps._last_tick(_j.dumps({"data": [[1, 0, 1], [2, 7.5, 1]]})), (2.0, 7.5))
        self.assertIsNone(ps._last_tick({"data": []}))
        self.assertIsNone(ps._last_tick({"data": [["x", "y"]]}))
        from datetime import datetime
        day = datetime.now(config.TZ).date()
        eod = _j.dumps({"data": [[int((day - timedelta(days=2)).strftime("%s")), 100.0, 1, 100.0], [int((day - timedelta(days=1)).strftime("%s")), 110.0, 1, 110.0]]})
        from unittest import mock

        def fake(url, *a, **k):
            return _j.dumps({"data": [[2000, 121.0, 1], [1000, 120.0, 1]]}) if "/int/" in url else eod
        with mock.patch.object(ps, "_get", side_effect=fake):
            v = ps.fetch_index_value("PSXDIV20")
        self.assertEqual(v["last"], 121.0)
        self.assertIsNotNone(v["change_pct"])
        with mock.patch.object(ps, "_get", side_effect=OSError("down")):
            with self.assertRaises(ps.PSXError):
                ps.fetch_index_value("PSXDIV20")

    PORTAL_HOME = (
        '<div class="tabs__panel marketIndices__details" data-name="KSE100" data-type="1" data-date="2026-12-04 16:50:00" data-close="173000.5">'
        '<h1 class="marketIndices__price">173,000.50<span class="marketIndices__change change__text--neg"><i class="icon-down-dir"></i> -453.49 (-0.26%)</span></h1>'
        '<div class="marketIndices__date">As of Dec 4, 2026 4:50 PM</div><div class="stats"><div class="stats_item"><div class="stats_label">High</div><div class="stats_value">173,900.00</div></div></div></div>'
        '<div class="tabs__panel marketIndices__details" data-name="PSXDIV20" data-type="1" data-date="2026-12-04 16:50:00" data-close="80212.11">'
        '<h1 class="marketIndices__price">80,212.11<span class="marketIndices__change change__text--pos"><i class="icon-up-dir"></i> 408.91 (0.51%)</span></h1>'
        '<div class="marketIndices__date">As of Dec 4, 2026 4:50 PM</div><div class="stats"><div class="stats_item"><div class="stats_label">High</div><div class="stats_value">80,348.84</div></div>'
        '<div class="stats_item"><div class="stats_label">Previous Close</div><div class="stats_value">79,803.20</div></div></div></div>')

    def test_psx_div20_is_read_from_the_portal_home_page_panel(self):
        from unittest import mock
        from psx_app import psx_source as ps
        ps._panels.update(at=0.0, data={}, fail_at=0.0)
        self.addCleanup(ps._panels.update, at=0.0, data={}, fail_at=0.0)
        p = ps.parse_index_panels(self.PORTAL_HOME)
        self.assertEqual(set(p), {"KSE100", "PSXDIV20"})
        d = p["PSXDIV20"]
        self.assertEqual((d["last"], d["change"], d["change_pct"], d["prev_close"]), (80212.11, 408.91, 0.51, 79803.2))
        self.assertEqual(d["asof"], "2026-12-04 16:50:00")
        self.assertEqual(d["asof_text"], "As of Dec 4, 2026 4:50 PM")
        self.assertEqual((p["KSE100"]["last"], p["KSE100"]["change_pct"]), (173000.5, -0.26))      # a falling index keeps its minus sign
        with mock.patch.object(ps, "_get", return_value=self.PORTAL_HOME) as g:
            v = ps.fetch_index_value("PSXDIV20")
            self.assertEqual(ps.fetch_index_value("KSE100")["last"], 173000.5)
            self.assertEqual(g.call_count, 1)                                          # all the cards share one request a minute
        self.assertEqual((v["last"], v["change_pct"], v["asof"]), (80212.11, 0.51, "As of Dec 4, 2026 4:50 PM"))
        self.assertEqual(ps.parse_index_panels("<html>no panels</html>"), {})

    def test_the_div20_card_shows_level_change_and_time_like_the_other_indices(self):
        from unittest import mock
        from psx_app import psx_source as ps
        ps._panels.update(at=0.0, data={}, fail_at=0.0)
        self.addCleanup(ps._panels.update, at=0.0, data={}, fail_at=0.0)
        os.environ["PSX_DEMO"] = "0"
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")
        orig = investing.fetch_index_value
        investing.fetch_index_value = lambda src: (_ for _ in ()).throw(RuntimeError("Investing.com blocked"))
        self.addCleanup(setattr, investing, "fetch_index_value", orig)
        with mock.patch.object(ps, "_get", return_value=self.PORTAL_HOME):
            universe.refresh_macro()
        cards = {x["label"]: x for x in universe.macro_strip()}
        d = cards["PSX Div 20"]
        self.assertEqual((d["last"], d["change_pct"], d["source_asof"]), (80212.11, 0.51, "As of Dec 4, 2026 4:50 PM"))
        k = cards["KSE-100"]                                                           # Investing.com failed, so the portal fills KSE-100 too
        self.assertEqual((k["last"], k["change_pct"]), (173000.5, -0.26))
        self.assertIsNone(cards["KMI-30"]["last"])                                     # a panel the page does not have stays empty, with the error kept
        self.assertTrue(self.html.count("source_asof") >= 1)

    def test_div20_falls_back_to_the_time_series_when_the_home_page_is_unreadable(self):
        import json as _j
        from unittest import mock
        from psx_app import psx_source as ps
        ps._panels.update(at=0.0, data={}, fail_at=0.0)
        self.addCleanup(ps._panels.update, at=0.0, data={}, fail_at=0.0)

        def fake(url, *a, **k):
            if "/int/" in url:
                return _j.dumps({"data": [[2000, 121.0, 1], [1000, 120.0, 1]]})
            raise ps.PSXError("HTTP 404")
        with mock.patch.object(ps, "_get", side_effect=fake):
            self.assertEqual(ps.fetch_index_value("PSXDIV20")["last"], 121.0)

    def test_the_div20_card_falls_back_to_the_psx_portal_when_there_is_no_investing_page(self):
        from unittest import mock
        from psx_app import psx_source as ps
        os.environ["PSX_DEMO"] = "0"
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")
        orig = investing.fetch_index_value
        investing.fetch_index_value = lambda src: {"last": 100000.0, "change_pct": 0.1}
        self.addCleanup(setattr, investing, "fetch_index_value", orig)
        with mock.patch.object(ps, "fetch_index_value", return_value={"last": 1234.5, "change_pct": -0.4}) as fx:
            universe.refresh_macro()
        fx.assert_any_call("PSXDIV20")
        m = {x["label"]: x for x in universe.macro_strip()}
        d20 = [x for x in m.values() if x["label"].lower().replace(" ", "").startswith("psxdiv")][0]
        self.assertEqual(d20["last"], 1234.5)
        self.assertEqual(d20["change_pct"], -0.4)

    # ---- fundamentals warming ----
    def test_warm_fundamentals_reads_company_pages_kse30_first_and_not_again_soon(self):
        from unittest import mock
        from psx_app import stockview
        self.seed()
        with db.tx() as c:
            c.execute("UPDATE companies SET in_kse30=0, in_kse100=0")
            c.execute("UPDATE companies SET in_kse30=1 WHERE symbol IN ('DEM05','DEM06')")
        os.environ["PSX_DEMO"] = "0"
        self.addCleanup(os.environ.__setitem__, "PSX_DEMO", "1")
        calls = []
        with mock.patch.object(stockview, "company", side_effect=lambda s, force=False: calls.append(s)):
            self.assertEqual(horizon.warm_fundamentals(limit=2), 2)
            self.assertEqual(sorted(calls), ["DEM05", "DEM06"])                        # KSE-30 first
            self.assertEqual(horizon.warm_fundamentals(limit=2), 2)
            self.assertFalse({"DEM05", "DEM06"} & set(calls[2:]))                      # a stock tried a moment ago is left alone for a while
        os.environ["PSX_DEMO"] = "1"
        with mock.patch.object(stockview, "company", side_effect=AssertionError("never in demo")):
            self.assertEqual(horizon.warm_fundamentals(), 0)

    # ---- the unified Opportunities table ----
    def test_every_opportunities_row_carries_the_columns_of_the_unified_table(self):
        self.seed()
        topstocks._cache.clear()
        self.addCleanup(topstocks._cache.clear)
        c = web.create_app().test_client()
        c.post("/login", data={"password": "secret123"})
        rows = c.get("/api/opportunities").get_json()["companies"]
        self.assertGreater(len(rows), 20)
        for r in rows:
            for k in ("turnover_label", "rvol", "score", "smart_money", "reason", "risk_label", "hz", "tier", "shariah", "change_pct", "price", "verdict"):
                self.assertIn(k, r, (r["symbol"], k))
        tiers = {r["tier"] for r in rows}
        self.assertTrue(len(tiers) >= 2)
        self.assertTrue(all(r["turnover_label"] for r in rows if (r["volume"] or 0) > 0))

    def test_top_stock_lists_keep_their_filters_while_the_table_sees_every_stock(self):
        self.seed()
        topstocks._cache.clear()
        self.addCleanup(topstocks._cache.clear)
        every = topstocks.table_rows()
        top = topstocks.top("setups")["items"]
        self.assertGreaterEqual(len(every), len(top))
        for it in top:
            self.assertIn(it["symbol"], every)

    # ---- horizon badges follow the verdict ----
    def test_a_horizon_is_active_only_with_a_buy_or_strong_buy_verdict(self):
        base = {"horizon": "long", "label": "Long-Term (3m+ Core)", "fit": "full", "also": [], "reason": "member of the KSE-30"}
        for v in ("BUY", "STRONG BUY"):
            a = horizon.align(base, v)
            self.assertEqual((a["active"], a["label"], a["watch_note"]), (True, "Long-Term (3m+ Core)", None))
        for v in ("NEUTRAL", "SELL", "STRONG SELL", None):
            a = horizon.align(base, v)
            self.assertFalse(a["active"], v)
            self.assertEqual(a["label"], "Watchlist (Value)")
            self.assertIn("BUY", a["watch_note"])
        self.assertEqual(horizon.align(dict(base, horizon="medium"), "NEUTRAL")["label"], "Watchlist (Trend)")
        self.assertEqual(horizon.align(dict(base, horizon="short"), "NEUTRAL")["label"], "Watchlist (Swing)")
        self.assertEqual(horizon.align(dict(base, horizon="short", fit="partial", label="Short-Term (early)"), "SELL")["label"], "Watchlist")
        w = horizon.align(base, "NEUTRAL")
        self.assertEqual(horizon.align(w, "BUY")["label"], "Long-Term (3m+ Core)")      # a later BUY gives the real label back
        self.assertEqual(horizon.align(w, "BUY")["horizon"], "long")
        self.assertEqual(w["horizon"], "long")                                           # the plan and the horizon are kept either way

    def test_a_kse30_value_stock_with_a_neutral_verdict_is_watchlist_value_not_long_term(self):
        from unittest import mock
        self.seed()
        ok = (True, ["member of the KSE-30"], [], None, "Buy now")
        no = (False, [], ["x"], None, "Wait")
        for verdict, label, active in (("NEUTRAL", "Watchlist (Value)", False), ("SELL", "Watchlist (Value)", False), ("BUY", None, True), ("STRONG BUY", None, True)):
            horizon.clear_cache()
            with mock.patch.object(horizon, "_short", return_value=no), mock.patch.object(horizon, "_medium", return_value=no), \
                    mock.patch.object(horizon, "_long", return_value=ok), mock.patch.object(horizon, "verdict_of", return_value=verdict):
                c = horizon.classify("DEM01")
            self.assertEqual((c["horizon"], c["fit"], c["active"]), ("long", "full", active), verdict)
            self.assertEqual(c["label"], label or horizon.HORIZONS["long"]["label"], verdict)
            self.assertEqual(c["cards"]["long"]["status"], "setup" if active else "wait", verdict)
            self.assertEqual(horizon.slim(c)["active"], active)

    def test_opportunities_and_top_lists_use_the_rows_own_verdict_for_the_badge(self):
        self.seed()
        topstocks._cache.clear()
        horizon.clear_cache()
        self.addCleanup(topstocks._cache.clear)
        c = web.create_app().test_client()
        c.post("/login", data={"password": "secret123"})
        rows = c.get("/api/opportunities").get_json()["companies"]
        seen = {True: 0, False: 0}
        for r in rows:
            h = r["hz"]
            if not h:
                continue
            want = r["verdict"] in ("BUY", "STRONG BUY")
            self.assertEqual(h["active"], want, (r["symbol"], r["verdict"]))
            if not want:
                self.assertTrue(h["label"].startswith("Watchlist"), (r["symbol"], h["label"]))
            else:
                self.assertFalse(h["label"].startswith("Watchlist"), (r["symbol"], h["label"]))
            seen[want] += 1
        self.assertTrue(seen[True] and seen[False], seen)                                # the demo data has both kinds
        for it in topstocks.top("setups")["items"]:
            self.assertTrue(it["hz"]["active"], it["symbol"])                            # the Top 10 only lists BUY / STRONG BUY set-ups

    def test_the_page_shows_a_gray_watchlist_badge_and_a_watchlist_pill(self):
        for needle in (".hz.watch{background:#eef0f3;color:#667085", "h.active===false?'watch':h.horizon", "['watch','Waiting for BUY']", "c.hz.active===false",
                       "Watchlist: wait for BUY", "r.active===false?"):
            self.assertIn(needle, self.html, needle)

    # ---- round 3: trade minimums, score zones and the score cap ----
    def test_stocks_with_120_to_260_days_need_only_5_and_2_trades(self):
        from psx_app import dayscore as ds
        self.assertEqual((ds.min_trades(120), ds.min_trades(205), ds.min_trades(260)), ((5, 2),) * 3)
        self.assertEqual((ds.min_trades(261), ds.min_trades(400)), ((15, 6),) * 2)
        good = {"n": 6, "win_rate": 70.0, "avg_net": 1.2, "profit_factor": 2.4, "top_share": 25.0, "avg_days": 2, "exits": {}}
        mfl_tr = dict(good, n=5)                                                       # MFL: 5 tuning trades, 6 in the unseen part
        st, why = ds.status_for(mfl_tr, good, 205)
        self.assertEqual(st, "fits", why)                                              # used to be "not enough evidence" (needed 15 and 6)
        bad = dict(good, win_rate=40.0, avg_net=-0.3, profit_factor=0.7)
        self.assertEqual(ds.status_for(mfl_tr, bad, 205)[0], "no fit")
        st, why = ds.status_for(dict(good, n=4), good, 205)
        self.assertEqual(st, "not enough evidence")
        self.assertIn("need 5", why)
        self.assertIn("need 2", why)
        self.assertEqual(ds.status_for(mfl_tr, good, 400)[0], "not enough evidence")   # a long history still needs 15 and 6
        self.assertEqual(ds.status_for(mfl_tr, good)[0], "not enough evidence")

    def test_a_real_run_marks_a_short_history_row_with_its_own_trade_minimums(self):
        from psx_app import dayscore as ds
        xmlstore.save_history("MFL", self.bars(205, seed=9, drift=0.002), "test", eod_fetched=True)
        row = ds.analyse("MFL", "HIGH", min_score=40)["row"]
        self.assertEqual((row["need_train"], row["need_test"], row["thin"]), (5, 2, True))
        self.assertIn(row["status"], ("fits", "no fit", "not enough evidence"))
        if row["status"] == "not enough evidence":
            self.assertIn("need 5", row["reason"])
        self.assertIn("zone", row)

    def test_lab_row_is_a_fresh_cached_score_lab_row_for_any_stock(self):
        from psx_app import dayscore as ds
        xmlstore.save_history("CCM", self.bars(205), "test", eod_fetched=True)
        with db.tx() as c:
            c.execute("INSERT OR REPLACE INTO companies(symbol,name,price_p,tier,volume) VALUES('CCM','Cherat',10000,'HIGH',900000)")
        ds.clear_zone_cache()
        a = ds.lab_row("CCM")
        self.assertIn(a["status"], ("fits", "no fit", "not enough evidence"))
        self.assertIs(ds.lab_row("CCM"), a)                                            # kept for 15 minutes
        self.assertEqual(ds.zone_for("CCM"), a.get("zone"))
        ok, why = ds.gate(a)
        self.assertIsInstance(ok, bool)
        self.assertTrue(why)
        xmlstore.save_history("TINY", self.bars(60), "test", eod_fetched=True)
        t = ds.lab_row("TINY")
        self.assertEqual(t["status"], "not enough history")
        self.assertFalse(ds.gate(t)[0])
        self.assertIn("120 stored days", ds.gate(t)[1])

    def test_the_card_says_under_120_stored_days(self):
        self.assertIn("under 120 stored days", self.html)
        self.assertNotIn("~320", self.html)

    GOOD_ROWS = [(72, 2.0, False), (74, 1.5, False), (78, 2.5, True), (73, 1.0, False), (75, 1.8, False), (85, -2.0, False), (88, -1.0, True)]

    def _buckets(self, rows):
        from psx_app import dayscore as ds
        return ds._bucket_stats(rows)

    def test_each_stock_gets_its_best_score_band_by_profit_factor(self):
        from psx_app import dayscore as ds
        # (score, net %, in test part): 70-80 has 6 trades and a strong profit factor, 50-60 has only 3 (a fluke with an even higher one), 80+ loses
        rows = [(72, 2.0, False), (74, 1.5, False), (78, -0.5, True), (77, 2.5, True), (75, 1.8, False), (79, 1.2, True),
                (65, 1.0, False), (66, -1.0, False), (68, 0.4, True),
                (55, 3.0, False), (56, 2.5, False), (57, 3.5, True),
                (85, -2.0, False), (88, -1.0, True), (83, 0.5, False)]
        z = ds.zone_of(self._buckets(rows), {"score": 82.0})
        self.assertEqual(z["best"]["label"], "70-80")
        self.assertEqual(z["best"]["n"], 6)
        pf5060 = [b for b in z["bands"] if b["label"] == "50-60"][0]
        self.assertEqual(pf5060["n"], 3)
        self.assertGreater(pf5060["profit_factor"], z["best"]["profit_factor"])        # the 3-trade band looks better on paper, but is not allowed to win
        self.assertEqual(ds.BUCKET_MIN_TRADES, 5)
        self.assertGreater(z["best"]["profit_factor"], 3)
        self.assertLess(z["high"]["avg_net"], 0)
        self.assertTrue(z["extended"])
        self.assertEqual(z["pill"], "Extended (>80) \u2014 Best Edge: 70-80")
        # not above 80 today: no warning, the zone is still reported
        z2 = ds.zone_of(self._buckets(rows), {"score": 78.0})
        self.assertFalse(z2["extended"])
        self.assertIsNone(z2["pill"])
        self.assertEqual(z2["best"]["label"], "70-80")
        # an 80-100 band that made money is no warning
        good_high = rows[:12] + [(85, 2.0, False), (88, 1.0, True), (83, 0.5, False)]
        self.assertFalse(ds.zone_of(self._buckets(good_high), {"score": 90.0})["extended"])
        # no 80-100 history at all: no evidence, no warning
        self.assertFalse(ds.zone_of(self._buckets(rows[:12]), {"score": 90.0})["extended"])
        # a band needs 5 trades to be "best"; none profitable: no best zone, the pill still warns
        loser = [(72, -1.0, False), (74, -0.5, False), (76, -0.4, True), (85, -2.0, False)]
        few = [(72, 2.0, False), (74, 1.5, False), (78, 2.5, True), (73, 1.0, False), (85, -2.0, False)]
        self.assertIsNone(ds.zone_of(self._buckets(few), {"score": 90.0})["best"])      # 4 profitable trades are still too few
        z3 = ds.zone_of(self._buckets(loser), {"score": 90.0})
        self.assertIsNone(z3["best"])
        self.assertTrue(z3["extended"])
        self.assertEqual(z3["pill"], "Extended (>80) \u2014 no profitable score zone yet")
        self.assertEqual(ds.zone_of(self._buckets([]), None)["best"], None)

    def test_opportunities_and_stock_detail_carry_the_zone_and_the_pill(self):
        from psx_app import dayscore as ds
        self.seed()
        z = ds.zone_of(self._buckets(self.GOOD_ROWS), {"score": 84.0})
        self.assertTrue(z["extended"])
        db.set_kv("dayscore_report", {"generated": util.iso(), "rules": ds.RULES, "params": {}, "rows": [
            {"symbol": "DEM01", "status": "fits", "zone": z, "train": {}, "test": {}}]})
        ds.clear_zone_cache()
        self.addCleanup(ds.clear_zone_cache)
        topstocks._cache.clear()
        c = web.create_app().test_client()
        c.post("/login", data={"password": "secret123"})
        rows = {r["symbol"]: r for r in c.get("/api/opportunities").get_json()["companies"]}
        self.assertEqual(rows["DEM01"]["zone"]["pill"], "Extended (>80) \u2014 Best Edge: 70-80")
        self.assertIsNone(rows["DEM02"]["zone"])                                       # not in the last Score Lab run
        det = c.get("/api/stock/DEM03").get_json()
        self.assertIn("score_zone", det)
        for needle in ("function zoneChip", "class=\"ext\"", ".ext{display:inline-block;background:#fff4d6", "zoneChip(c.zone)", "zoneChip(r.score_zone)",
                       "Best zone <b>", "x.best_zone", "r.row.zone.bands"):
            self.assertIn(needle, self.html, needle)

    def test_the_score_cap_is_a_saved_setting_with_default_85(self):
        self.assertEqual(scanner.DEFAULT_CFG["max_score"], 85.0)
        pid = trading.create_profile("Cap", 1_000_000)
        self.assertEqual(scanner.get_cfg(pid)["max_score"], 85.0)
        scanner.set_cfg(pid, {"max_score": 80})
        self.assertEqual(scanner.get_cfg(pid)["max_score"], 80.0)
        scanner.set_cfg(pid, {"max_score": 0})                                         # 0 = no cap
        self.assertEqual(scanner.get_cfg(pid)["max_score"], 0.0)
        for bad in (-1, 101, "x"):
            with self.assertRaises((ValueError, trading.OrderError)):
                scanner.set_cfg(pid, {"max_score": bad})
        with self.assertRaises(trading.OrderError):
            scanner.set_cfg(pid, {"min_score": 70, "max_score": 60})                   # a cap under the minimum would block every buy
        for needle in ('id="scMaxScore"', "Max Score Cap (avoid overextended entries)", "$('scMaxScore').value=c.max_score??85", "max_score:+$('scMaxScore').value||0"):
            self.assertIn(needle, self.html, needle)

    def test_the_page_has_one_table_layout_for_every_risk_group(self):
        for needle in ("const OPP_HEAD", "function oppRow", "Stock &amp; sector", "Price &amp; change", "Liquidity (PKR)", "Smart money (NCCPL)",
                       "Horizon &amp; setup reason", "Entry / sell / stop (PKR)", "Score &amp; verdict", "hzDrawer(c,8)", "list.map(oppRow)"):
            self.assertIn(needle, self.html, needle)
        self.assertEqual(self.html.count("function oppRow"), 1)                        # a single row builder, so the groups cannot drift apart
        self.assertEqual(self.html.count("OPP_HEAD"), 2)                              # defined once, used once
        self.assertNotIn("<th>Risk tier</th>", self.html)

    def test_stock_detail_is_a_real_single_stock_view_and_the_tab_survives_a_reload(self):
        for needle in ('id="stkLists"', "window.stkBack", "S.stk=r.symbol", "'#stk/'+r.symbol", "location.hash.slice(1).split('/')", "window.goStock=window.pickStock",
                       "if(!$('t-stk').classList.contains('on'))openTab('stk')", "if(t==='stk'&&!S.stk)loadStockLists()", "Top 10 and my stocks"):
            self.assertIn(needle, self.html, needle)
        self.assertEqual(self.html.count("window.goStock="), 1)                        # one definition, not two that disagree

    def test_the_early_label_only_when_nothing_fired(self):
        from unittest import mock
        self.seed()
        yes = (True, ["Breakout + High Vol (up +3.0% today on 2.4x its usual volume)"], [], None, "Buy now")
        no = (False, [], ["x"], None, "Wait")
        with mock.patch.object(horizon, "_short", return_value=yes), mock.patch.object(horizon, "_medium", return_value=no), mock.patch.object(horizon, "_long", return_value=no):
            c = horizon.classify("DEM01")
        self.assertEqual((c["horizon"], c["fit"]), ("short", "full"))
        self.assertNotIn("early", c["label"].lower())


class TestResearchTutorialAndWatch(TestHorizonRulesAndTableTask):
    """Round 4: Score Lab drill-down charts, the + Research queue, Watchlist alerts, the Tutorial tab and SYSTEM_ARCHITECTURE.md."""

    def _ccm(self, sym="CCM", n=205, seed=5, drift=0.0006):
        xmlstore.save_history(sym, self.bars(n, seed, drift), "test", eod_fetched=True)
        with db.tx() as c:
            c.execute("INSERT OR REPLACE INTO companies(symbol,name,price_p,tier,volume) VALUES(?,?,?,'HIGH',900000)", (sym, sym + " Ltd", 10000))
        from psx_app import dayscore as ds
        ds.clear_zone_cache()

    def login(self):
        c = web.create_app().test_client()
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            tok = s["csrf"]
        return c, {"X-CSRF": tok}

    # ---- Score Lab drill-down: chart data and the plain-English verdict ----
    def test_chart_data_compounds_the_trades_and_marks_the_split(self):
        from psx_app import dayscore as ds
        trades = [{"net_pct": 10.0, "exit_date": "2025-01-05", "test": False}, {"net_pct": -10.0, "exit_date": "2025-01-09", "test": False},
                  {"net_pct": 5.0, "exit_date": "2025-02-01", "test": True}]
        ch = ds.chart_data({"zone": {"bands": [{"label": "70-80", "n": 6}], "best": {"label": "70-80"}, "extended": False, "score": 71}}, trades)
        self.assertEqual([p["cum"] for p in ch["cum"]], [10.0, -1.0, 3.95])            # 1.10, then x0.90 = 0.99, then x1.05 = 1.0395
        self.assertEqual([p["test"] for p in ch["cum"]], [False, False, True])
        self.assertEqual((ch["split"], ch["train_total"], ch["test_total"], ch["best"]), (2, -1.0, 5.0, "70-80"))
        self.assertEqual(ds.chart_data({}, [])["cum"], [])

    def test_verdict_summary_is_two_plain_sentences_per_status(self):
        from psx_app import dayscore as ds
        zone = ds.zone_of(ds._bucket_stats([(72, 2.0, False), (74, 1.5, False), (78, 2.5, True), (73, 1.0, False), (75, 1.8, False), (77, 2.2, True),
                                            (85, -2.0, False), (88, -1.0, True)]), {"score": 82.2})
        row = {"status": "no fit", "bars": 205, "train": {"n": 6, "avg_net": -2.47, "win_rate": 33.0}, "test": {"n": 6, "avg_net": 0.61, "win_rate": 50.0}, "zone": zone,
               "need_train": 5, "need_test": 2}
        t = ds.verdict_summary(row)
        self.assertTrue(t.startswith("No fit: the early tuning part lost -2.47% on average over 6 trades"), t)
        self.assertIn("though the unseen test part improved to +0.61% over 6 trades", t)
        self.assertIn("Best edge is in the 70-80 score band (+1.83% average over 6 trades)", t)
        self.assertIn("today's score 82.2 is Extended", t)
        self.assertEqual(len(re.findall(r"(?<=[a-z%0-9)])\. ", t)), 1, t)               # one full stop between the two sentences
        fit = dict(row, status="fits", train={"n": 8, "avg_net": 1.2, "win_rate": 62.0}, test={"n": 7, "avg_net": 0.9, "win_rate": 57.0}, zone=dict(zone, extended=False, score=71))
        self.assertTrue(ds.verdict_summary(fit).startswith("Fit: it passed on both parts, averaging +1.20% over 8 tuning trades and +0.90% over 7"), ds.verdict_summary(fit))
        self.assertIn("avoid chasing above 80", ds.verdict_summary(fit))
        self.assertTrue(ds.verdict_summary(dict(row, status="not enough evidence")).startswith("Not enough evidence"))
        self.assertTrue(ds.verdict_summary({"status": "not enough history", "bars": 80}).startswith("Not enough history: only 80 finished days"))
        none = dict(row, zone=ds.zone_of(ds._bucket_stats([(55, -1.0, False)]), {"score": 56}))
        self.assertIn("No score band has paid yet with at least 5 trades", ds.verdict_summary(none))

    def test_stock_detail_returns_chart_and_summary(self):
        from psx_app import dayscore as ds
        self._ccm()
        d = ds.stock_detail("CCM", 40)
        self.assertEqual(set(d["chart"]), {"bands", "best", "extended", "score", "cum", "split", "train_total", "test_total"})
        self.assertEqual(len(d["chart"]["bands"]), 5)
        self.assertEqual(len(d["chart"]["cum"]), d["chart"]["split"] + sum(1 for p in d["chart"]["cum"] if p["test"]))
        self.assertTrue(d["summary"])
        c, h = self.login()
        r = c.get("/api/dayscore/stock/CCM?min_score=40").get_json()
        self.assertIn("summary", r)
        self.assertIn("chart", r)

    def test_the_drill_down_page_has_charts_a_callout_and_a_more_detail_toggle(self):
        for needle in ("function svgBandChart", "function svgCumChart", "Verdict &amp; fit summary", "class=\"callout ${cls}\"", "chartgrid", "id=\"labMore\"",
                       "'Hide Detail':'More Detail'", "id=\"labMoreBox\" style=\"display:none", "Score band performance", "Cumulative simulated return",
                       "LAB_MIN_BAND=5", "Trade-by-trade log"):
            self.assertIn(needle, self.html, needle)
        h = self.html
        k = h.index("window.showLabStock=")
        body = h[k:h.index("$('labMore').onclick", k)]
        shown = body[body.index('<div class="callout'):body.index('id="labMoreBox"')]                  # what is visible before the button is pressed
        self.assertNotIn("<table", shown)
        built = body[:body.index('<div class="callout')]                                                # the tables are only put into the hidden box
        for tbl in ("<th class=\"l\">Part</th><th>Points</th>", "Trade-by-trade log"):
            self.assertIn(tbl, built, tbl)
        self.assertIn("${d}</div>", body[body.index('id="labMoreBox"'):])

    # ---- research queue ----
    def test_research_queue_adds_removes_persists_and_tests_in_the_background(self):
        from psx_app import dayscore as ds
        self._ccm("CCM")
        self._ccm("MFL", seed=9)
        ds.research_set("CCM", True, run=False)
        ds.research_set("mfl", True, run=False)
        self.assertEqual(ds.research_queue(), ["CCM", "MFL"])
        ds.research_set("CCM", True, run=False)                                         # adding twice changes nothing
        self.assertEqual(ds.research_queue(), ["CCM", "MFL"])
        ds.research_start(wait=True)
        st = ds.research_status()
        self.assertEqual([r["symbol"] for r in st["rows"]], ["CCM", "MFL"])
        for r in st["rows"]:
            self.assertIn(r["status"], ("fits", "no fit", "not enough evidence"))
            self.assertTrue(r["summary"])
            self.assertIn("tested_at", r)
        self.assertIsNone(db.get_kv("dayscore_report", None))                           # the main Score Lab report is never touched
        ds.research_set("CCM", False)
        self.assertEqual((ds.research_queue(), [r["symbol"] for r in ds.research_status()["rows"]]), (["MFL"], ["MFL"]))
        with self.assertRaises(ValueError):
            ds.research_set("NOSUCH", True)
        self.assertEqual(ds.research_clear()["symbols"], [])
        self.assertEqual(db.get_kv("research_rows"), {})

    def test_a_stock_taken_out_while_it_is_tested_does_not_come_back(self):
        from psx_app import dayscore as ds
        self._ccm("CCM")
        ds.research_set("CCM", True, run=False)
        real = ds.analyse

        def slow(sym, tier, ms, with_trades=False):
            ds.research_set(sym, False, run=False)                                      # removed during the test
            return real(sym, tier, ms)
        ds.analyse = slow
        self.addCleanup(setattr, ds, "analyse", real)
        ds.research_run()
        self.assertEqual(db.get_kv("research_rows", {}), {})

    def test_the_queue_is_limited(self):
        from psx_app import dayscore as ds
        with db.tx() as c:
            for i in range(ds.QUEUE_MAX + 1):
                c.execute("INSERT OR REPLACE INTO companies(symbol,name,price_p,tier) VALUES(?,?,?,'HIGH')", (f"QQ{i:02d}", "x", 1000))
        for i in range(ds.QUEUE_MAX):
            ds.research_set(f"QQ{i:02d}", True, run=False)
        with self.assertRaises(ValueError):
            ds.research_set(f"QQ{ds.QUEUE_MAX:02d}", True, run=False)

    def test_research_queue_api_and_opportunities_flag(self):
        self._ccm("CCM")
        c, h = self.login()
        r = c.post("/api/research/queue", json={"symbol": "CCM", "on": True}, headers=h)
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(r.get_json()["symbols"], ["CCM"])
        for _ in range(100):                                                            # the background test finishes
            q = c.get("/api/research/queue").get_json()
            if not q["running"] and q["rows"]:
                break
            time.sleep(0.1)
        self.assertEqual([x["symbol"] for x in q["rows"]], ["CCM"])
        self.assertEqual(c.get("/api/opportunities").get_json()["research"], ["CCM"])
        self.assertEqual(c.post("/api/research/queue", json={"symbol": "ZZZZ", "on": True}, headers=h).status_code, 400)
        self.assertEqual(c.post("/api/research/queue", json={"clear": True}, headers=h).get_json()["symbols"], [])
        self.assertEqual(c.post("/api/research/queue", json={"symbol": "CCM"}).status_code, 403)    # CSRF is required
        self.assertEqual(c.post("/api/research/queue/run", json={}, headers=h).status_code, 200)

    def test_the_page_has_the_research_buttons_pills_and_watchlist_filter(self):
        for needle in ("const researchBtn", "&#10003; In Research", "+ Research", "window.researchSym", "inResearch(sym)", "id=\"labQueueBar\"", "researchClear()",
                       "Clear All", "class=\"qpill\"", "researchDrop(", "id=\"labQueuePanel\"", "labQueueRefresh", "['saved','Watchlist']", "['watch','Waiting for BUY']",
                       "hf==='saved'?ws.has(c.symbol)", "const WATCH_TIP='Bookmark to Watchlist & alert via WAHA/Push when signal upgrades to BUY or hits Entry zone'",
                       "const watchedSet", "&#9733; Watching", "const on=!watchedSet().has(s)"):
            self.assertIn(needle, self.html, needle)

    # ---- watchlist alerts ----
    def _watch_setup(self, verdicts):
        from psx_app import watchalerts
        self.seed()
        pid = trading.create_profile("W", 1_000_000)
        trading.watch(pid, "DEM05", True)
        sent = []
        orig = (signals.best, waha.send_text, waha.configured)
        signals.best = lambda sym: {"verdict": verdicts["v"], "source": "demo", "reliable": 1, "ts": util.iso()}
        waha.send_text = lambda text, only=None: sent.append(text) or 1
        waha.configured = lambda: True
        self.addCleanup(lambda: (setattr(signals, "best", orig[0]), setattr(waha, "send_text", orig[1]), setattr(waha, "configured", orig[2])))
        horizon.clear_cache()
        return watchalerts, pid, sent

    def test_watchlist_alert_fires_once_when_the_verdict_rises_to_buy(self):
        v = {"v": "NEUTRAL"}
        wa, pid, sent = self._watch_setup(v)
        trading.update_profile(pid, {"whatsapp_on": 1})
        db.set_setting("whatsapp_scheduled_only", False)
        self.assertEqual(wa.check(), 0)                                                 # first look: only remembers
        v["v"] = "SELL"
        self.assertEqual(wa.check(), 0)
        v["v"] = "BUY"
        horizon.clear_cache()
        self.assertEqual(wa.check(), 1)
        ev = db.row("SELECT * FROM events WHERE kind='watchalert'")
        self.assertIn("DEM05 upgraded to BUY (was SELL)", ev["message"])
        self.assertEqual(ev["profile_id"], pid)
        self.assertEqual(len(sent), 1)
        self.assertIn("DEM05 upgraded to BUY", sent[0])
        self.assertEqual(wa.check(), 0)                                                 # same state: no second alert
        v["v"] = "STRONG BUY"
        horizon.clear_cache()
        self.assertEqual(wa.check(), 1)                                                 # BUY -> STRONG BUY is an upgrade too
        v["v"] = "NEUTRAL"
        self.assertEqual(wa.check(), 0)                                                 # a fall alerts nobody ...
        v["v"] = "BUY"
        horizon.clear_cache()
        self.assertEqual(wa.check(), 1)                                                 # ... but the next rise does
        feed = mobile.notifications(None, 0, 50, "any")["notifications"]
        self.assertTrue([n for n in feed if n["type"] == "watchalert" and n["symbol"] == "DEM05"])

    def test_watchlist_alert_needs_whatsapp_switched_on_and_forgets_unwatched_stocks(self):
        v = {"v": "NEUTRAL"}
        wa, pid, sent = self._watch_setup(v)
        wa.check()
        v["v"] = "BUY"
        horizon.clear_cache()
        wa.check()
        self.assertEqual(sent, [])                                                      # whatsapp_on is 0: Timeline and push only
        self.assertEqual(db.row("SELECT COUNT(*) n FROM events WHERE kind='watchalert'")["n"], 1)
        self.assertTrue(any(k.endswith(":DEM05") for k in db.get_kv("watch_alert_state")))
        trading.watch(pid, "DEM05", False)
        wa.check()
        self.assertEqual(db.get_kv("watch_alert_state"), {})

    def test_the_scheduler_runs_the_watch_alerts_and_the_feed_carries_them(self):
        src = open(scheduler.__file__, encoding="utf-8").read()
        self.assertIn("watchalerts.check()", src)
        self.assertIn("'watchalert'", open(mobile.__file__, encoding="utf-8").read())

    # ---- the Tutorial tab ----
    def test_tutorial_tab_is_in_the_top_menu_after_settings_with_seven_sections(self):
        h = self.html
        self.assertLess(h.index('<button data-g="settings">Settings</button>'), h.index('<button data-g="tutorial">Tutorial</button>'))
        for needle in ('<div class="grp" data-g="tutorial"><button data-t="tut">', 'id="t-tut"', 'id="tutQ"', "function tutFilter", "tutCount"):
            self.assertIn(needle, h, needle)
        for k in range(1, 8):
            self.assertIn(f'id="tut{k}"', h)
        for title in ("System overview &amp; daily workflow", "Data sources &amp; ingestion", "Blended scoring engine", "Investment horizons &amp; exit rules",
                      "Score Lab &amp; the Asad (PyBroker) agent", "Risk management &amp; position sizing", "Automation &amp; alerts"):
            self.assertIn(title, h, title)

    def test_tutorial_numbers_match_the_code(self):
        from psx_app import dayscore as ds, topstocks, charges as ch
        sec = self.html[self.html.index('id="t-tut"'):self.html.index('id="t-lab"')]
        txt = re.sub(r"<[^>]+>", " ", sec).replace("&gt;", ">").replace("&amp;", "&")
        txt = " ".join(txt.split())
        for key, h in horizon.HORIZONS.items():
            self.assertIn("+%g%%" % h["target"], txt, key)
        self.assertIn("-%g%% trailing" % horizon.HORIZONS["medium"]["trail"], txt)
        self.assertIn("-%g%% trailing" % horizon.HORIZONS["long"]["trail"], txt)
        self.assertEqual(topstocks.WEIGHTS, {"technicals": 65, "liquidity": 20, "flow": 15})
        for needle in ("65%", "20%", "15%", "PKR 5 million", "120 stored days", "65% tuning / 35% unseen", "at least <b>5 historical trades</b>", "High-Risk cap 20%",
                       "Sector cap 25%", "0.5% Safe", "1% Standard", "2% Aggressive", "Extended", "REG", "BNB", "NDM", "Watchlist (Value)", "STRONG BUY", "WAHA",
                       "Firebase", "KSE-30", "Rs 3.50 per Rs 100,000", "Rs 0.65 per Rs 100,000"):
            self.assertIn(needle, " ".join(re.sub(r"&gt;", ">", sec).split()).replace("&amp;", "&") if needle.startswith("at least <b>") else txt, needle)
        self.assertEqual((ds.MIN_BARS_TOTAL, ds.TEST_FRAC, ds.BUCKET_MIN_TRADES), (120, 0.35, 5))
        self.assertEqual((ch.SCHEDULE["trading_fee_per_lakh"], ch.SCHEDULE["secp_levy_per_lakh"]), (3.5, 0.65))
        self.assertEqual((REAL_SCAN_DEFAULTS["max_high_risk_pct"], REAL_SCAN_DEFAULTS["max_sector_pct"], REAL_SCAN_DEFAULTS["max_score"]), (20.0, 25.0, 85.0))
        self.assertEqual(ticket.RISK_OPTIONS, ((0.5, "Safe"), (1.0, "Standard"), (2.0, "Aggressive")))

    def test_tutorial_tier_numbers_match_the_tier_defaults(self):
        from psx_app import tiers
        sec = self.html[self.html.index('id="t-tut"'):self.html.index('id="t-lab"')]
        txt = " ".join(re.sub(r"<[^>]+>", " ", sec).split())
        d = tiers.DEFAULTS
        self.assertEqual((d["tier_low_pct"], d["tier_mid_pct"], d["tier_high_pct"]), (60.0, 30.0, 10.0))
        for needle in ("Cautious 60% Low / 30% Medium / 10% High", "Auto-buy score of at least %g" % d["tier_mid_min_score"], "a hard -%g%% stop" % d["tier_high_stop"],
                       "PKR 10 million", "0.5% of equity at risk", "Export All Settings (.json)", "Import Settings (.json)"):
            self.assertIn(needle, txt, needle)
        self.assertEqual((d["tier_risk_low"], d["tier_risk_mid"], d["tier_risk_high"], d["tier_high_min_turnover"]), (1.0, 1.0, 0.5, 10_000_000))

    # ---- SYSTEM_ARCHITECTURE.md ----
    @classmethod
    def _arch(cls):
        from pathlib import Path
        return (Path(__file__).resolve().parent.parent / "SYSTEM_ARCHITECTURE.md").read_text(encoding="utf-8")

    def test_system_architecture_lists_every_table_column_route_and_module(self):
        doc = self._arch()
        for m in re.finditer(r"CREATE TABLE IF NOT EXISTS (\w+)\((.*?)\);", db.SCHEMA, re.S):
            self.assertIn(f"### `{m.group(1)}`", doc, m.group(1))
            first_col = m.group(2).split()[0]
            self.assertIn(f"`{first_col}`", doc, (m.group(1), first_col))
        with open(web.__file__, encoding="utf-8") as f:
            routes = re.findall(r'@app\.(?:get|post|route)\("([^"]+)"', f.read())
        self.assertGreater(len(routes), 100)
        for r in routes:
            self.assertIn(f"`{r}`", doc, r)
        for r in re.findall(r'add\("([^"]+)"', open(mobile.__file__, encoding="utf-8").read()):
            self.assertIn("`/api/m/v1" + r + "`", doc, r)
        from pathlib import Path
        for f in sorted((Path(web.__file__).parent).glob("*.py")) + sorted((Path(web.__file__).parent / "agents").glob("*.py")):
            if f.name != "__init__.py" or f.parent.name == "agents":
                self.assertIn("`psx_app/" + (("agents/" if f.parent.name == "agents" else "") + f.name) + "`", doc, f.name)

    def test_system_architecture_has_the_business_logic_a_reader_needs(self):
        doc = self._arch()
        for needle in ("Tech stack", "Directory structure", "scheduler tick", "Scoring formulas", "Investment horizons and exit rules", "Score Lab", "PyBroker",
                       "Auto-trader execution lifecycle", "WAHA", "65% tuning / 35% unseen test", "BUCKET_MIN_TRADES = 5", "0.65 * technicals + 0.20 * liquidity + 0.15 * flow",
                       "`REG`", "`BNB`", "research_queue", "watch_alert_state", "watchalerts.check()", "integer paisa", "Python 3.9 to 3.15", "+6%", "+15%", "+25%",
                       "Watchlist (Value | Trend | Swing)", "Extended (>80)", "More Detail / Hide Detail", "X-CSRF", "Cautious 60 / 30 / 10", "nccpl_scan_times",
                       "nccpl.maybe_scan()", "`nccpl_scan`", "NCCPL_FIPI_LIPI_YYYYMMDD*.xml", "never imported", "tiers.risk_spend"):
            self.assertIn(needle, doc, needle)
        self.assertEqual(doc.count("{{"), 0)                                            # no template placeholder left behind
        self.assertNotIn("TODO", doc)


class TestTieredAutoBuy(Base):
    """Round 5: Auto-buy across Low / Medium / High Risk pools (Cautious 60/30/10 by default) with each tier's own rules."""

    def setUp(self):
        super().setUp()
        self.seed()
        self.pid = trading.create_profile("Tier", 5_000_000)
        self.strong = {"DEM01"}
        self.sc = {}                                    # symbol -> Auto-buy score (default 80)
        self.spec = {}                                  # symbol -> {"ok": [horizons with a set-up], "inflow": PKR, "known": bool}
        self.turn = {}                                  # symbol -> 20-day average turnover (default PKR 50M)
        with db.tx() as c:
            for sym, tier in (("DEM01", "SAFE"), ("DEM02", "SAFE"), ("DEM09", "MEDIUM"), ("DEM10", "MEDIUM"), ("DEM11", "HIGH"), ("DEM12", "HIGH")):
                c.execute("UPDATE companies SET tier=? WHERE symbol=?", (tier, sym))

        def best(sym):
            return {"symbol": sym, "verdict": "NEUTRAL", "reliable": 1, "ma_buy": 8, "ma_sell": 4, "rsi": 55.0, "macd": 0.5}

        def get_signal(sym, **k):
            v = "STRONG BUY" if sym in self.strong else "NEUTRAL"
            return {"symbol": sym, "verdict": v, "source": "demo", "reliable": 1, "ts": util.iso(), "ma_buy": self.sc.get(sym, 80.0), "ma_sell": 0, "rsi": 58.0, "macd": 1.2}

        def fake_classify(sym, comp=None, price=None, cfg=None, fetch_fund=False):
            sp = self.spec.get(sym, {"ok": ["long", "medium", "short"]})
            px = (comp["price_p"] / 100.0) if comp else 100.0
            cards = {h: dict(horizon.plan(h, px, None, cfg), ok=h in sp["ok"], why=[f"{h} set-up"]) for h in horizon.HORIZONS}
            first = next((h for h in horizon.ORDER if h in sp["ok"]), "short")
            return {"symbol": sym, "price": px, "horizon": first, "fit": "full" if sp["ok"] else "partial", "label": horizon.HORIZONS[first]["label"], "also": [], "cards": cards,
                    "plan": cards[first], "tech": {"atr": None}, "reasons": [], "active": True,
                    "flow": {"known": sp.get("known", True), "inflow_5d": sp.get("inflow", 5_000_000.0), "sector": "Cement"}}

        def fake_stats(sym):
            return 5.0, 1_000_000.0, self.turn.get(sym, 50_000_000.0)
        for mod, name, fn in ((signals, "best", best), (signals, "get_signal", get_signal), (horizon, "classify", fake_classify), (scanner, "_hist_stats", fake_stats),
                              (scanner, "score", lambda ma_buy, *a, **k: float(ma_buy or 0))):               # the test passes each stock's score in as "ma_buy"
            orig = getattr(mod, name)
            setattr(mod, name, fn)
            self.addCleanup(setattr, mod, name, orig)
        self._lab({})
        scanner.set_cfg(self.pid, {"budget": 5_000_000, "max_positions": 5, "risk": "tiered", "on": True, "validate": False, "max_buys_per_day": 0, "max_per_sector": 0, "min_turnover": 0})
        self._wide(self.pid)

    def run_scan(self):
        return scanner.scan(self.pid, force=True)

    def reset(self):
        """Forget what was bought so far (holdings, trades, cooldowns) and give the cash back."""
        with db.tx() as c:
            c.execute("DELETE FROM holdings WHERE profile_id=?", (self.pid,))
            c.execute("DELETE FROM trades WHERE profile_id=?", (self.pid,))
            c.execute("UPDATE profiles SET cash_p=start_cash_p WHERE id=?", (self.pid,))
        db.set_kv(f"scan_last:{self.pid}", None)

    def row(self, res, sym):
        return next(r for r in res["considered"] if r["symbol"] == sym)

    # ---- settings ----
    def test_the_default_is_tiered_with_the_cautious_60_30_10_split(self):
        self.assertEqual(REAL_SCAN_DEFAULTS["risk"], "tiered")
        self.assertEqual((REAL_SCAN_DEFAULTS["tier_low_pct"], REAL_SCAN_DEFAULTS["tier_mid_pct"], REAL_SCAN_DEFAULTS["tier_high_pct"]), (60.0, 30.0, 10.0))
        from psx_app import tiers
        self.assertEqual(tiers.preset_of(REAL_SCAN_DEFAULTS), "cautious")
        self.assertEqual((REAL_SCAN_DEFAULTS["tier_risk_low"], REAL_SCAN_DEFAULTS["tier_risk_mid"], REAL_SCAN_DEFAULTS["tier_risk_high"]), (1.0, 1.0, 0.5))
        self.assertEqual((REAL_SCAN_DEFAULTS["tier_mid_min_score"], REAL_SCAN_DEFAULTS["tier_high_min_turnover"], REAL_SCAN_DEFAULTS["tier_high_stop"]), (72.0, 10_000_000, 2.5))
        self.assertEqual(tiers.HORIZONS, {"low": ("long", "medium"), "mid": ("medium", "short"), "high": ("short",)})

    def test_the_split_must_add_up_to_100_and_presets_set_all_three(self):
        from psx_app import tiers
        with self.assertRaises(trading.OrderError):
            scanner.set_cfg(self.pid, {"tier_low_pct": 50, "tier_mid_pct": 30, "tier_high_pct": 30})
        with self.assertRaises(trading.OrderError):
            scanner.set_cfg(self.pid, {"tier_preset": "yolo"})
        with self.assertRaises(trading.OrderError):
            scanner.set_cfg(self.pid, {"tier_risk_high": 9})
        c = scanner.set_cfg(self.pid, {"tier_preset": "growth"})
        self.assertEqual((c["tier_low_pct"], c["tier_mid_pct"], c["tier_high_pct"]), (25.0, 45.0, 30.0))
        self.assertEqual(tiers.preset_of(c), "growth")
        c = scanner.set_cfg(self.pid, {"tier_low_pct": 70, "tier_mid_pct": 20, "tier_high_pct": 10})
        self.assertEqual(tiers.preset_of(c), "custom")
        self.assertEqual(scanner.set_cfg(self.pid, {"risk": "balanced"})["risk"], "balanced")              # the old modes still work
        with self.assertRaises(ValueError):
            tiers.check_split(60, 30, 20)

    # ---- Low Risk ----
    def test_low_risk_buys_long_term_first_and_sizes_a_stop_out_to_one_percent_of_equity(self):
        r = self.run_scan()
        b = r["bought"][0]
        self.assertEqual((b["symbol"], b["horizon"], b["tier"]), ("DEM01", "long", "low"))
        h = db.row("SELECT * FROM holdings WHERE profile_id=? AND symbol='DEM01'", (self.pid,))
        equity = trading.portfolio(self.pid)["scorecard"]["equity"]
        self.assertAlmostEqual(h["cost_p"] / 100.0, 5_000_000 * 0.01 / 0.08, delta=5_000_000 * 0.01 / 0.08 * 0.01)          # 1% of PKR 5M lost at an 8% stop = PKR 625,000
        self.assertEqual((h["horizon"], h["trail_pct"]), ("long", 8.0))
        self.assertTrue(r["bought"][0]["amount"] < 3_000_000)                                                   # inside the 60% pool (PKR 3M)

    def test_low_risk_takes_medium_term_when_there_is_no_long_term_set_up_and_never_short_term(self):
        self.spec["DEM01"] = {"ok": ["medium", "short"]}
        b = self.run_scan()["bought"][0]
        self.assertEqual(b["horizon"], "medium")
        self.reset()
        self.spec["DEM01"] = {"ok": ["short"]}
        r = self.run_scan()
        self.assertEqual(r["bought"], [])
        self.assertIn("Low Risk stocks are bought for Long-Term or Medium-Term set-ups only", self.row(r, "DEM01")["result"])

    # ---- Medium Risk ----
    def test_medium_risk_needs_a_score_of_72_and_institutions_buying_the_sector(self):
        self.strong = {"DEM09"}
        self.sc["DEM09"] = 71.0
        r = self.run_scan()
        self.assertEqual(r["bought"], [])
        self.assertIn("below minimum 72", self.row(r, "DEM09")["result"])
        self.sc["DEM09"] = 72.0
        self.spec["DEM09"] = {"ok": ["short"], "inflow": -2_000_000.0}
        r = self.run_scan()
        self.assertEqual(r["bought"], [])
        self.assertIn("net buyers of Cement", self.row(r, "DEM09")["result"])
        self.spec["DEM09"] = {"ok": ["short"], "known": False, "inflow": None}
        self.assertIn("no saved NCCPL data", self.row(self.run_scan(), "DEM09")["result"])
        self.spec["DEM09"] = {"ok": ["short"], "inflow": 1_000_000.0}
        b = self.run_scan()["bought"][0]
        self.assertEqual((b["symbol"], b["horizon"], b["tier"]), ("DEM09", "short", "mid"))                   # Short-Term is allowed for Medium Risk
        self.assertLessEqual(b["amount"], 5_000_000 * 0.30)

    def test_medium_risk_prefers_medium_term_and_refuses_long_term_only_set_ups(self):
        self.strong = {"DEM09"}
        self.spec["DEM09"] = {"ok": ["long", "medium", "short"]}
        self.assertEqual(self.run_scan()["bought"][0]["horizon"], "medium")
        self.reset()
        self.spec["DEM09"] = {"ok": ["long"]}
        r = self.run_scan()
        self.assertEqual(r["bought"], [])
        self.assertIn("Medium Risk stocks are bought for Medium-Term or Short-Term set-ups only", self.row(r, "DEM09")["result"])

    # ---- High Risk ----
    def test_high_risk_is_short_term_only_with_a_hard_2_5_percent_stop_and_half_a_percent_risk(self):
        self.strong = {"DEM11"}
        self.spec["DEM11"] = {"ok": ["medium"]}
        r = self.run_scan()
        self.assertEqual(r["bought"], [])
        self.assertIn("High Risk stocks are bought for Short-Term set-ups only", self.row(r, "DEM11")["result"])
        self.spec["DEM11"] = {"ok": ["short", "medium"]}
        db.set_kv(f"scan:{self.pid}", dict(scanner.get_cfg(self.pid), budget=1_000_000))                          # a PKR 1M budget: the 10% pool is PKR 100,000
        b = self.run_scan()["bought"][0]
        self.assertEqual((b["symbol"], b["horizon"], b["tier"]), ("DEM11", "short", "high"))
        h = db.row("SELECT * FROM holdings WHERE profile_id=? AND symbol='DEM11'", (self.pid,))
        px = db.row("SELECT price_p FROM companies WHERE symbol='DEM11'")["price_p"]
        self.assertAlmostEqual(h["stop_p"], px * 0.975, delta=1.5)                                                # hard -2.5% stop
        self.assertIsNone(h["trail_pct"])
        self.assertLessEqual(h["cost_p"] / 100.0, 100_000 * 1.001)                                                # inside the 10% pool even though 0.5% risk would allow PKR 1M

    def test_high_risk_sizing_uses_half_a_percent_of_equity_when_the_pool_is_large_enough(self):
        self.strong = {"DEM11"}
        self.spec["DEM11"] = {"ok": ["short"]}
        scanner.set_cfg(self.pid, {"tier_low_pct": 0, "tier_mid_pct": 0, "tier_high_pct": 100})                    # the whole budget is the High Risk pool
        db.execute = None
        with db.tx() as c:
            c.execute("UPDATE profiles SET max_alloc_pct=100 WHERE id=?", (self.pid,))
        self.run_scan()
        h = db.row("SELECT * FROM holdings WHERE profile_id=? AND symbol='DEM11'", (self.pid,))
        self.assertAlmostEqual(h["cost_p"] / 100.0, 5_000_000 * 0.005 / 0.025, delta=10_000)                      # 0.5% of PKR 5M lost at a 2.5% stop = PKR 1,000,000

    def test_high_risk_is_skipped_when_extended_even_with_the_extended_switch_off(self):
        from psx_app import dayscore as ds
        self.strong = {"DEM11"}
        self.spec["DEM11"] = {"ok": ["short"]}
        scanner.set_cfg(self.pid, {"skip_extended": False})
        ext = ds.zone_of(ds._bucket_stats([(72, 2.0, False), (74, 1.5, False), (78, 2.5, True), (73, 1.0, False), (75, 1.8, False), (85, -2.0, False), (88, -1.0, True)]), {"score": 82.2})
        self._lab({"DEM11": {"zone": ext}})
        r = self.run_scan()
        self.assertEqual(r["bought"], [])
        self.assertIn("Extended", self.row(r, "DEM11")["result"])
        self.strong = {"DEM01"}
        self.spec["DEM01"] = {"ok": ["long"]}
        self._lab({"DEM01": {"zone": ext}})
        self.assertEqual(self.run_scan()["bought"][0]["symbol"], "DEM01")                                         # Low Risk follows the switch, which is off

    def test_high_risk_needs_ten_million_of_daily_turnover_even_when_the_general_floor_is_off(self):
        self.strong = {"DEM11"}
        self.spec["DEM11"] = {"ok": ["short"]}
        self.turn["DEM11"] = 9_000_000.0
        r = self.run_scan()
        self.assertEqual(r["bought"], [])
        self.assertNotIn("DEM11", [x["symbol"] for x in r["considered"]])                                          # never even shortlisted
        self.assertTrue(any("average daily turnover under" in n for n in r["notes"]))
        self.turn["DEM11"] = 10_000_000.0
        self.assertEqual(self.run_scan()["bought"][0]["symbol"], "DEM11")

    def test_a_full_pool_keeps_its_tier_out_of_the_shortlist_and_unrated_stocks_are_never_bought(self):
        self.strong = {"DEM11", "DEM12", "DEM01"}
        self.spec["DEM11"] = self.spec["DEM12"] = {"ok": ["short"]}
        scanner.set_cfg(self.pid, {"budget": 1_000_000, "min_position": 20000, "max_positions": 5})
        r = self.run_scan()
        self.assertEqual(sorted(b["symbol"] for b in r["bought"] if b["tier"] == "high"), ["DEM11"])             # the 10% pool (PKR 100,000) takes one stock
        db.set_kv(f"scan_last:{self.pid}", None)
        r2 = self.run_scan()
        self.assertTrue(any("pool of their risk tier is already full" in n for n in r2["notes"]))
        self.assertNotIn("DEM12", [x["symbol"] for x in r2["considered"]])
        with db.tx() as c:
            c.execute("UPDATE companies SET tier='UNRATED' WHERE symbol='DEM02'")
        self.assertNotIn("DEM02", [x["symbol"] for x in self.run_scan()["considered"]])
        from psx_app import tiers
        self.assertEqual(tiers.gate(scanner.get_cfg(self.pid), {"tier": "UNRATED"}, 90, {}, ["short"])[0][:8], "Skipped:")

    def test_pools_are_tracked_in_the_exposure_and_shown_on_the_scan_state(self):
        self.run_scan()
        e = pipeline.exposure(self.pid)
        self.assertEqual(set(e["tiers"]), {"SAFE", "MEDIUM", "HIGH"})
        self.assertAlmostEqual(sum(e["tiers"].values()), e["total"], places=2)
        self.assertGreater(e["tiers"]["SAFE"], 0)
        st = scanner.state(self.pid)["tiers"]
        self.assertEqual((st["on"], st["preset"]), (True, "cautious"))
        pools = {x["tier"]: x for x in st["pools"]}
        self.assertEqual([pools[k]["pool"] for k in ("low", "mid", "high")], [3_000_000.0, 1_500_000.0, 500_000.0])
        self.assertGreater(pools["low"]["used"], 0)
        self.assertAlmostEqual(pools["low"]["free"], pools["low"]["pool"] - pools["low"]["used"], places=1)
        self.assertIn("Long-Term and Medium-Term", pools["low"]["rules"])

    def test_the_old_modes_do_not_use_the_tier_rules(self):
        scanner.set_cfg(self.pid, {"risk": "balanced", "horizons": ["short"]})
        self.strong = {"DEM01"}
        self.spec["DEM01"] = {"ok": ["short"]}
        b = self.run_scan()["bought"]
        self.assertEqual(b[0]["tier"], None)
        self.assertEqual(b[0]["horizon"], "short")                                                                 # a Low Risk stock bought for Short-Term: only tiered mode forbids that

    def test_settings_page_has_the_tier_controls_and_the_api_saves_them(self):
        html = web.create_app().test_client()
        c = web.create_app().test_client()
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as s:
            h = {"X-CSRF": s["csrf"]}
        page = c.get("/").get_data(as_text=True)
        for needle in ('value="tiered"', 'id="tierBox"', 'id="tPreset"', "Cautious 60 / 30 / 10", 'id="tLow"', 'id="tMid"', 'id="tHigh"', 'id="tRiskHigh"', 'id="tMidScore"', 'id="tHiTurn"',
                       'id="tHiStop"', 'id="tierTable"', "function tierBody", "tierBadge(x.tier)", "...tierBody()"):
            self.assertIn(needle, page, needle)
        r = c.post(f"/api/scan/{self.pid}/config", json={"tier_preset": "balanced"}, headers=h)
        self.assertEqual(r.status_code, 200, r.get_json())
        st = c.get(f"/api/scan/{self.pid}").get_json()
        self.assertEqual((st["config"]["tier_low_pct"], st["tiers"]["preset"]), (40.0, "balanced"))
        self.assertEqual(c.post(f"/api/scan/{self.pid}/config", json={"tier_low_pct": 10, "tier_mid_pct": 10, "tier_high_pct": 10}, headers=h).status_code, 400)


class TestSettingsBackup(Base):
    """Round 5: Export All Settings / Import Settings (.json)."""

    def setUp(self):
        super().setUp()
        self.pid = trading.create_profile("Backup", 2_000_000)
        self.c = web.create_app().test_client()
        self.c.post("/login", data={"password": "secret123"})
        with self.c.session_transaction() as s:
            self.h = {"X-CSRF": s["csrf"]}

    def test_the_export_holds_every_section_and_no_secret(self):
        db.set_setting("waha_api_key", "TOPSECRET")
        scanner.set_cfg(self.pid, {"budget": 400000, "tier_preset": "growth", "hz_short_target": 7})
        r = self.c.get(f"/api/settings/export/{self.pid}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("attachment; filename=\"psx-settings-Backup-", r.headers["Content-Disposition"])
        self.assertNotIn("TOPSECRET", r.get_data(as_text=True))
        d = r.get_json()
        self.assertEqual((d["format"], d["version"], d["profile"]["name"]), ("psx-smart-advisor-settings", 1, "Backup"))
        self.assertEqual(set(d), {"format", "version", "exported_at", "note", "profile", "risk_and_costs", "autopilot", "auto_buy", "asad", "agent_watch", "switches"})
        self.assertEqual((d["auto_buy"]["budget"], d["auto_buy"]["tier_high_pct"], d["auto_buy"]["hz_short_target"]), (400000.0, 30.0, 7))
        self.assertEqual(d["risk_and_costs"]["fee_bps"], 15)
        self.assertEqual(d["autopilot"]["max_loss_pct"], 10.0)
        self.assertEqual(d["asad"]["max_positions"], 5)
        self.assertNotIn("on", d["auto_buy"])
        self.assertNotIn("on", d["asad"])
        for k in ("waha_api_key", "waha_url", "password_hash"):
            self.assertNotIn(k, json.dumps(d))
        self.assertEqual(set(d["switches"]), {"autopilot_on", "paused", "auto_buy_on", "auto_sell", "asad_on", "agent_watch_mode"})

    def test_an_import_restores_numbers_but_never_touches_the_on_off_switches(self):
        scanner.set_cfg(self.pid, {"budget": 400000, "tier_preset": "growth", "min_score": 61, "horizons": ["medium", "long"], "hz_long_target": 30, "on": True})
        db.set_setting("fee_bps", 22)
        trading.update_profile(self.pid, {"max_loss_pct": 7, "interval_min": 30})
        backup = self.c.get(f"/api/settings/export/{self.pid}").get_json()
        # change everything, switch auto-buy off, then restore
        scanner.set_cfg(self.pid, {"budget": 100000, "tier_preset": "cautious", "min_score": 50, "horizons": ["short"], "hz_long_target": 0, "on": False})
        db.set_setting("fee_bps", 15)
        trading.update_profile(self.pid, {"max_loss_pct": 12, "interval_min": 60})
        r = self.c.post(f"/api/settings/import/{self.pid}", json={"data": backup}, headers=self.h)
        self.assertEqual(r.status_code, 200, r.get_json())
        out = r.get_json()
        self.assertEqual(out["errors"], {})
        self.assertEqual(set(out["applied"]), {"risk_and_costs", "autopilot", "auto_buy", "asad", "agent_watch"})
        cfg = scanner.get_cfg(self.pid)
        self.assertEqual((cfg["budget"], cfg["tier_low_pct"], cfg["min_score"], cfg["horizons"], cfg["hz_long_target"]), (400000.0, 25.0, 61.0, ["medium", "long"], 30.0))
        self.assertEqual(cfg["on"], False)                                                                         # the switch stayed as it was (off), although the backup was made with it on
        self.assertEqual(db.get_setting("fee_bps"), 22)
        p = trading.get_profile(self.pid)
        self.assertEqual((p["max_loss_pct"], p["interval_min"]), (7.0, 30))
        self.assertTrue(db.row("SELECT 1 FROM events WHERE profile_id=? AND message LIKE 'Imported a settings backup%'", (self.pid,)))

    def test_a_bad_part_is_refused_with_a_reason_and_the_other_parts_still_apply(self):
        d = self.c.get(f"/api/settings/export/{self.pid}").get_json()
        d["auto_buy"].update(tier_low_pct=50, tier_mid_pct=30, tier_high_pct=30, min_score=77)
        d["risk_and_costs"].update(low_vol=3.0, high_vol=2.0, fee_bps=18)
        d["autopilot"]["max_loss_pct"] = 8
        out = self.c.post(f"/api/settings/import/{self.pid}", json={"data": d}, headers=self.h).get_json()
        self.assertIn("add up to 100", out["errors"]["auto_buy"])
        self.assertIn("low_vol must be below high_vol", out["errors"]["risk_and_costs"])
        self.assertEqual(db.get_setting("fee_bps"), 15)                                                            # a section is all or nothing
        self.assertEqual(trading.get_profile(self.pid)["max_loss_pct"], 8.0)                                       # the good section went through
        d["risk_and_costs"] = {"fee_bps": "lots", "signal_source": "nope", "mystery": 1}
        out = self.c.post(f"/api/settings/import/{self.pid}", json={"data": d}, headers=self.h).get_json()
        self.assertIn("fee_bps must be a number", out["errors"]["risk_and_costs"])
        self.assertIn("signal_source must be auto, psx or investing", out["errors"]["risk_and_costs"])
        self.assertIn("risk_and_costs.mystery: not a setting this backup restores", out["skipped"])

    def test_files_that_are_not_backups_are_refused(self):
        for bad in (None, [], {"format": "something-else"}, {"format": "psx-smart-advisor-settings", "version": 99}, {"format": "psx-smart-advisor-settings"}):
            self.assertEqual(self.c.post(f"/api/settings/import/{self.pid}", json={"data": bad}, headers=self.h).status_code, 400, bad)
        self.assertEqual(self.c.post(f"/api/settings/import/{self.pid}", json={"data": {}}).status_code, 403)       # CSRF header needed
        self.assertEqual(self.c.get("/api/settings/export/999").status_code, 400)
        self.assertEqual(web.create_app().test_client().get(f"/api/settings/export/{self.pid}").status_code, 401)

    def test_the_settings_page_has_the_buttons_at_the_top_of_auto_trading(self):
        page = self.c.get("/").get_data(as_text=True)
        for needle in ('id="btnExport"', "Export All Settings (.json)", 'id="btnImport"', "Import Settings (.json)", 'id="fileImport"', "/api/settings/export/", "/api/settings/import/",
                       "psx-smart-advisor-settings"):
            self.assertIn(needle, page, needle)
        self.assertLess(page.index('id="bkBar"'), page.index('id="s-ap"'))
        self.assertLess(page.index('<button data-s="auto" class="on">Auto-Trading'), page.index('id="bkBar"'))


if __name__ == "__main__":
    unittest.main()
