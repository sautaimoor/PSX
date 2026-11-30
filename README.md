# PSX Smart Advisor & Autopilot Simulator

Mock-money decision support for the Pakistan Stock Exchange: discovers companies from PSX, sorts them into
three risk tiers, shows Investing.com technical verdicts, lets you trade with virtual PKR (manually or via an
autopilot with profit/loss guardrails) and sends WhatsApp updates through WAHA. No paid APIs, no LLMs.

## Quick start (Windows)

* Double-click **`start_psx.bat`**: first run creates the environment and installs packages, then opens the dashboard.
* **`run_checks.bat`**: offline tests + live test of PSX / Investing.com (do this once first).
* `start_psx.bat demo`: same app with fake data in `demo_home`.
* **`autostart_on.bat` / `autostart_off.bat`**: start automatically when you log in to Windows.

## Production (LAN) and public access

* **`start_prod.bat`** serves the dashboard at **http://192.168.10.4:8501/** (edit HOST/PORT inside the file if the PC's IP changes)
  with the waitress production server. `autostart_on.bat` now starts this one at Windows login.
* **`open_firewall_lan.bat`** (run as Administrator) lets only `192.168.10.x` reach port 8501.
* Public address `119.160.105.112:84` = a router port-forward: external TCP 84 -> 192.168.10.4:8501.
* Built-in protections: login required, password set only from the local network on first run (8+ characters),
  5 wrong passwords lock that IP for 15 minutes, CSRF tokens, security headers, 12-hour sessions.
* **Risk:** plain HTTP over the internet exposes the password and the dashboard (which holds your WAHA key and
  can place mock trades) to anyone on the path. Prefer a VPN (e.g. Tailscale) or HTTPS in front of it
  (Cloudflare Tunnel / Caddy); with an HTTPS proxy set the environment variable `PSX_HTTPS=1`.

## Does it follow market hours?

Yes, automatically, as long as the app is running. A 60-second tick checks PSX hours (PKT): Mon-Thu 09:15-15:30,
Fri 09:15-12:00 and 14:30-16:30, closed Sat/Sun and on dates listed under `holidays` in settings. With "PSX market hours only"
ticked (default) a profile's autopilot and WhatsApp messages run only inside those windows and resume when the market
opens. Quotes refresh only while the market is open, daily history refreshes once a day. The app does not wake the PC:
keep it on and awake (Windows power settings: Sleep = Never) during market hours.

## Run it manually (Windows, from this folder)

```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python psx_cli.py check        # offline syntax + test-suite (about 15 seconds)
python psx_cli.py selftest     # LIVE test of PSX + Investing.com, saves raw samples to data\selftest
python psx_cli.py discover     # first run downloads history for every company (a few minutes)
python psx_cli.py serve        # dashboard at http://127.0.0.1:5000 (first visit: choose a password)
```

Try everything with fake data first: add `--demo` to any command (uses ./demo_home, never touches real data).

## How it decides

| Piece | Source | Notes |
|---|---|---|
| Company universe, index membership | PSX index pages (KSE100, KSE30, KMI30, PSXDIV20, KMI all-shares) | Discovered dynamically, no stock list in code |
| Price history, volatility, tiers | PSX official daily closing files (`/download/mkt_summary/<date>.Z`), about 205 trading days, stdev of 90 daily returns | Safe < 1.5%, High >= 2.5% (editable); Safe also needs KSE-30 or PSX Div 20 |
| Shariah tag | KMI-30 / KMI all-shares | Shows **Unverified** (never "Conventional") if the all-shares list could not be loaded |
| Verdict, RSI, MACD, MA tally, news | Investing.com technical + news pages, cached ~50 min | Only for held, watched and manually refreshed stocks |
| Fallback verdict | Computed from PSX prices | Labelled "computed"; can trigger **sells** only, never buys |

Order of authority: guardrails (max profit / max loss) > autopilot signals > manual orders. Manual buys are
protected from signal sells unless you tick "Autopilot may sell my manual buys". After an automated sell a stock
is on a 2-day cooldown. Fees (15 bps/side) and PSX circuit limits (+/-7.5%) are simulated. Reset keeps trade
history (hidden unless you tick "include before last reset").

## Files

* `psx_autopilot.db` - SQLite: profiles, holdings, trades, settings.
* `data/history/SYMBOL.xml` - daily prices built from PSX's daily closing files (first run downloads about 200 small files, 1-3 minutes; after that one file per day). Prices are rescaled automatically on bonus/split/dividend dates using PSX's own previous-close (LDCP). If a download fails, live quotes are accumulated as daily bars so nothing is lost.
* `data/signals/`, `data/news/`, `data/cache/` - Investing.com snapshots, headlines, name matching cache.

## WAHA

Settings tab: URL (e.g. `http://localhost:3000`), session, optional API key, your number (`03xx...` or `92...`).
Turn on "WhatsApp each cycle" per profile; with a 60-minute interval and market-hours-only that is about 7
messages a day. A review message is also sent every 180 days. "Send to WhatsApp now" is on the Portfolio tab.

## Caveats

* PSX's `/timeseries` chart endpoints require a token generated by the website's own page script, so this app does not use them; the official daily download files are used instead.
* Investing.com's terms restrict automated access. The app throttles (3-6 s between requests), caches, and
  backs off for 30-60 minutes on HTTP 429/403 or a Cloudflare page. Personal use only.
* Investing.com and PSX page layouts are not under our control. `selftest` shows what parses; if something
  fails, zip `data\selftest` and send it so the parsers can be adjusted. A saved page can be tested with
  `python psx_cli.py parse-file page.html`.
* The app must be running (PC awake) for autopilot and WhatsApp to work. One process only.
* Simulated trading, technical indicators only. Not investment advice.


## URL Manager (if a link stops working)
Open the dashboard tab **URL Manager**. It lists every address the app reads (PSX index pages, screener, daily price
file, company page; Investing.com technical/news/components/index pages). Edit a URL, press **Save**, then **Test**
(runs the app's real parser and says what it found). **Reset** returns to the default. Only https addresses on
dps.psx.com.pk and investing.com are accepted, and placeholders such as `{code}`, `{slug}`, `{date}`, `{symbol}` must stay.

The second table on that page maps each PSX symbol to its Investing.com page. Paste the stock's Investing.com URL
(for example `https://www.investing.com/equities/oil---gas-dev-technical`) and press Save, then Test. **Auto-match all
index companies** retries the automatic matching. Filter "Held / watched and not verified" shows the stocks that matter first.

Last checked on 2026-11-27 from a normal browser: all default URLs return data. The old `/market-watch` page no
longer exists on PSX, so the app now uses `/screener` for the whole-market list.

## Auto-buy (Autopilot & WAHA Settings > Auto-buy)
Set a spending limit (PKR), the maximum number of stocks, the risk level you accept and a minimum score. Turn it on and
the autopilot scans every discovered stock each cycle, checks the best 12 candidates on Investing.com, and buys those
with a fresh STRONG BUY and a high enough score, spread across the stocks and never above the limit or your "max
allocation per stock". Autopilot then manages them like any other position (max profit, max loss, STRONG SELL exit).
"Scan & buy now" runs it immediately. The score (0-100) rewards broad moving-average agreement, RSI between 45 and 65,
positive MACD, 20-day momentum and volatility, and penalises stocks already near their daily limit. It is a rule-based
ranking, not a forecast: it can't guarantee profit. All money is simulated.
