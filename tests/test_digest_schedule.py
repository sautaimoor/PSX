"""Tests for the 3-message daily WhatsApp schedule (Morning, Midday Update, Day-End + Summary)
and scheduled-only mode that silences per-cycle autopilot, watchlist, price-order, and review spam."""
import unittest
from datetime import datetime

from tests.test_core import Base
from psx_app import autopilot, config, db, digest, horizon, priceorders, signals, trading, util, waha, watchalerts, web


class TestDigestThreeMessages(Base):
    def setUp(self):
        super().setUp()
        self.seed()
        self.a = trading.create_profile("Ali", 1_000_000)
        self.b = trading.create_profile("Sara", 500_000)
        self.sent = []
        orig = (waha.send_text, waha.configured, digest._refresh)
        waha.send_text = lambda text, only=None: self.sent.append(text) or 1
        waha.configured = lambda: True
        digest._refresh = lambda: None
        self.addCleanup(lambda: (setattr(waha, "send_text", orig[0]), setattr(waha, "configured", orig[1]), setattr(digest, "_refresh", orig[2])))

    def at(self, hh, mm, day=1):        # 2026-12-01 is Tuesday
        return datetime(2026, 12, day, hh, mm, tzinfo=config.TZ)

    def _set_px(self, sym, price_p):
        with db.tx() as c:
            c.execute("UPDATE companies SET price_p=?, quote_updated=? WHERE symbol=?", (price_p, util.iso(), sym))

    def test_three_scheduled_messages_with_capital_invested_shares_updated_values_and_summary(self):
        self._set_px("DEM01", 10_000)   # PKR 100.00
        self._set_px("DEM02", 20_000)   # PKR 200.00
        trading.place_order(self.a, "DEM01", "BUY", 1000, "MANUAL", "")
        trading.place_order(self.a, "DEM02", "BUY", 500, "MANUAL", "")
        with db.tx() as c:
            c.execute("UPDATE trades SET ts='2026-12-01T09:35:00+05:00' WHERE profile_id=?", (self.a,))

        # 1. Morning message (09:30): Capital, Invested, live In stocks, Cash, Total, Shares trading
        digest.maybe_send(self.at(9, 30))
        self.assertEqual(len(self.sent), 1)
        m1 = self.sent[0]
        for token in (
            "*PSX day start (1/3)*",
            "*Ali*",
            "Capital: PKR 1,000,000",
            "Invested: PKR",
            "In stocks: PKR 200,000 (2 positions)",
            "Shares trading:",
            "DEM01: 1,000 sh",
            "DEM02: 500 sh",
            "*Sara*",
            "Capital: PKR 500,000",
            "Invested: PKR 0",
            "Shares trading: None (all cash)",
            "*All profiles*",
        ):
            self.assertIn(token, m1)
        self.assertNotIn("Today:", m1)

        # Duplicate tick at 10:00 sends nothing
        digest.maybe_send(self.at(10, 0))
        self.assertEqual(len(self.sent), 1)

        # 2. Midday update (12:30): prices move up -> same message format with updated values
        self._set_px("DEM01", 10_500)   # +5% -> PKR 105,000
        self._set_px("DEM02", 21_000)   # +5% -> PKR 105,000 (total in stocks = 210,000)
        digest.maybe_send(self.at(12, 30))
        self.assertEqual(len(self.sent), 2)
        m2 = self.sent[1]
        for token in (
            "*PSX midday update (2/3)*",
            "Capital: PKR 1,000,000",
            "In stocks: PKR 210,000 (2 positions)",
            "105.00 (PKR 105,000",
            "210.00 (PKR 105,000",
            "Shares trading:",
            "*All profiles*",
        ):
            self.assertIn(token, m2)
        self.assertNotIn("Today:", m2)

        # Duplicate tick at 13:15 sends nothing
        digest.maybe_send(self.at(13, 15))
        self.assertEqual(len(self.sent), 2)

        # 3. Day-end update + Summary (15:30): prices move further -> updated values + Daily Summary
        self._set_px("DEM01", 11_000)   # PKR 110,000
        self._set_px("DEM02", 22_000)   # PKR 110,000 (total in stocks = 220,000, +20,000 on the day)
        digest.maybe_send(self.at(15, 30))
        self.assertEqual(len(self.sent), 3)
        m3 = self.sent[2]
        for token in (
            "*PSX day end (3/3)*",
            "Capital: PKR 1,000,000",
            "In stocks: PKR 220,000 (2 positions)",
            "110.00 (PKR 110,000",
            "220.00 (PKR 110,000",
            "Today: PKR +20,000",
            "Trades today: 2 buy, 0 sell",
            "Overall: PKR",
            "*All profiles* (Daily Summary)",
        ):
            self.assertIn(token, m3)

        # Duplicate tick at 16:00 sends nothing -> strictly 3 messages all day!
        digest.maybe_send(self.at(16, 0))
        self.assertEqual(len(self.sent), 3)

    def test_scheduled_only_mode_mutes_autopilot_watchalert_priceorder_and_review_spam(self):
        self.assertTrue(db.get_setting("whatsapp_scheduled_only"))
        trading.update_profile(self.a, {"whatsapp_on": 1, "autopilot_on": 1, "market_hours_only": 0})
        # 1) Autopilot cycle does NOT send WhatsApp spam
        res = autopilot.run_cycle(self.a, force=True, notify=True)
        self.assertNotIn("whatsapp", res)
        self.assertEqual(self.sent, [])
        # 2) Long-term review is muted
        self.assertEqual(autopilot.due_reviews(), [])
        # 3) Watchlist upgrade does NOT send WhatsApp spam (still logs timeline event!)
        trading.watch(self.a, "DEM05", True)
        verdict = {"v": "SELL"}
        orig_best = signals.best
        signals.best = lambda sym: {"verdict": verdict["v"], "source": "demo", "reliable": 1, "ts": util.iso()}
        self.addCleanup(setattr, signals, "best", orig_best)
        horizon.clear_cache()
        watchalerts.check()
        verdict["v"] = "BUY"
        horizon.clear_cache()
        self.assertEqual(watchalerts.check(), 1)
        self.assertEqual(self.sent, [])
        # 4) Price order notification is muted
        priceorders._notify(self.a, "Price order filled")
        self.assertEqual(self.sent, [])
        # 5) Scheduled digest STILL sends normally!
        digest.maybe_send(self.at(9, 30))
        self.assertEqual(len(self.sent), 1)

    def test_api_endpoints_and_ui_for_three_scheduled_messages(self):
        app = web.create_app()
        c = app.test_client()
        c.post("/login", data={"password": "secret123"})
        with c.session_transaction() as sess:
            h = {"X-CSRF": sess["csrf"]}

        # Preview & test-send for Midday (2/3)
        r = c.get("/api/digest?kind=mid")
        self.assertEqual(r.status_code, 200)
        j = r.get_json()
        self.assertIn("*PSX midday update (2/3)*", j["preview"])
        self.assertEqual(j["status"]["mid_time"], "12:30")
        self.assertTrue(j["status"]["scheduled_only"])

        r2 = c.post("/api/digest/send", json={"kind": "mid"}, headers=h)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("(Test send)", self.sent[0])

        # Settings validation for digest_mid_time & whatsapp_scheduled_only
        self.assertEqual(c.post("/api/settings", json={"digest_mid_time": "25:99"}, headers=h).status_code, 400)
        self.assertEqual(
            c.post("/api/settings", json={"digest_mid_time": "13:00", "whatsapp_scheduled_only": True}, headers=h).status_code,
            200,
        )
        self.assertEqual(db.get_setting("digest_mid_time"), "13:00")

        # UI contains all 3 slots and anti-spam checkbox
        html = c.get("/").get_data(as_text=True)
        for token in ('id="dgOnly"', 'id="dgMidOn"', 'id="dgMidT"', 'id="btnDgPrevM"', 'id="btnDgSendM"'):
            self.assertIn(token, html)


if __name__ == "__main__":
    unittest.main()
