# PSX Smart Advisor & Autopilot Simulator

Mock-money decision support for the Pakistan Stock Exchange: discovers companies from PSX, sorts them into
three risk tiers, shows Investing.com technical verdicts, lets you trade with virtual PKR (manually or via an
autopilot with profit/loss guardrails) and sends WhatsApp updates through WAHA. No paid APIs, no LLMs.

## Quick start (Windows)

* Double-click **`bat\control.bat`**: a menu that starts, stops and restarts the server, opens the dashboard, pushes/pulls
  updates through GitHub, runs the checks, backs up the database and turns auto-start on or off. It shows whether the
  server is running, the version, auto-start and the last backup at the top. It also takes a command:
  `bat\control.bat status|start|stop|restart|open|local|demo|push|pull|backup|checks|autostart`.
* All scripts live in the **`bat`** folder; the address, port and GitHub settings are in **`bat\config.bat`** (or menu option S).
* First run creates the environment and installs packages. Do `bat\run_checks.bat` once first (offline tests + live test of PSX / Investing.com).
* `bat\start_psx.bat demo`: same app with fake data in `demo_home`.
* `bat\autostart_on.bat` / `autostart_off.bat`: start automatically when you log in to Windows.
* `bat\backup_db.bat`: copies the database to `backups\` (newest 14 kept); `pull_on_prod.bat` does this before every update.

## Production (LAN) and public access

* **`bat\start_prod.bat`** serves the dashboard at **http://192.168.10.4:8501/** (change HOST/PORT in `bat\config.bat` if the PC's IP changes)
  with the waitress production server. `bat\autostart_on.bat` starts this one at Windows login.
* **`bat\open_firewall_lan.bat`** (run as Administrator) lets only your local network (taken from HOST) reach the port.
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

**Price orders (manual trading).** In Portfolio Monitor press **Set price** on a holding, or **Buy** a stock and choose **At a price**. Pick Buy or Sell, the shares and a price; the window shows today's limits and day range and says when the order would fire ("Sell when the price rises to ..."). A price outside today's limits cannot be reached, so you get a caution and must tick a box to set it anyway. Waiting orders are listed under Portfolio Monitor with a Cancel button. They are day orders, placed as normal manual trades when the price is reached (checked every minute against quotes that refresh every few minutes, never on a quote older than 20 minutes), and are cancelled by a profile reset. The same is available in the Mobile API.

Order of authority: guardrails (max profit / max loss) > autopilot signals > manual orders. Manual buys are
protected from signal sells unless you tick "Autopilot may sell my manual buys". After an automated sell a stock
is on a 2-day cooldown (a stock sold by the robot at a loss waits 5 trading days instead; both are in Settings > Risk & costs). Fees (15 bps/side) and PSX circuit limits (+/-7.5%) are simulated. Reset keeps trade
history (hidden unless you tick "include before last reset").

## Files

* `SYSTEM_ARCHITECTURE.md` - one file that explains the whole code base (stack, folders, every table and route, formulas, back-test and auto-trader logic, WAHA). Hand it to an AI assistant before asking it to change anything.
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


## Score Lab (daily short-term score, test only)

Tab "Score Lab" (or `python psx_cli.py score-lab run|stock`). **Nothing trades from it.** It answers one question before anything is built on top of it: does a 0-100 score for daily, short-term, high-risk trading actually predict results on this market?

- Points: signal 25 (STRONG BUY 25, BUY 15, NEUTRAL/SELL/STRONG SELL cannot be bought), moving averages agreeing (MA buy/sell) 15, indicators agreeing 10, RSI 10, MACD and trend strength 10, 20-day momentum 10, volume 10, closeness to support 10. Also blocked: up 5% or more today, and average volume under 200,000 (High risk) or 50,000 (others).
- Each stock's stored history is replayed day by day using only the days before. Trade: buy next open (close if no open stored); stop 1x ATR% (2-4%); target 1.5x the stop; stop moves to the entry after a gain equal to the stop; out on SELL/STRONG SELL or at the close of day 3; stop wins if both are touched the same day; a gap through the stop sells at the open; a day locked at the lower circuit sells next day. PSX charges both ways plus assumed slippage (High 0.30%, Medium 0.15%, Safe 0.05%) are paid.
- **At least 120 stored days** are needed (the old 320-day check is gone). The first 40 or more days only warm the indicators up (`max(40, min(200, days - 120))`), so the tested stretch is 120 days when the history allows it, and **the first 65% of it is the tuning part and the newest 35% is kept unseen** (a stock with 205 stored days: 85 warm-up, 78 tuning, 42 unseen; at exactly 120 days the tested stretch is 80 days). A stock such as CCM with 205 stored days runs at once and fills the win-rate and profit-factor table. Every saved report is stamped with the rules it was made under: a report saved by older code (for example one that says "205 finished days stored (need 320)") is not shown any more, and the scheduler re-runs it with the same settings within a minute of the new version starting; **Run again** always tests every stock from the stored history.
- **How many trades a stock needs.** A stock with 120 to 260 stored days cannot make many signals, so it is judged as **Fit** or **No fit** with at least **5 trades in the tuning part and 2 in the unseen part** (the old 15 and 6 still apply above 260 days). Such a row is marked **thin**: it is a first look, not proof. Below those minimums it stays "not enough evidence" (the reason says how many trades it had and how many it needs). The summary card says "not enough history: under 120 stored days".
- **Optimal score zone (per stock).** For every stock the lab also keeps the results of its own signals by score band (40-50, 50-60, 60-70, 70-80, 80-100). The stock's **best zone** is the band with the highest profit factor among bands with at least **5 trades** and a positive average net return (so a 3-trade fluke cannot beat a 6-trade band) (for example *70-80*); it is shown in the lab table, in the stock's detail with the full band table, on **Trade > Opportunities** (under the score), on **Stock Detail**, and next to each checked stock in the **Auto-buy** scan table. When the stock's Score Lab score today is **over 80** and its **80-100 band lost money on average**, an amber pill **"Extended (>80) \u2014 Best Edge: 70-80"** warns that buying now is chasing a peak that did not pay for this stock. A stock with no 80-100 history gets no warning (there is no evidence either way). The zones come from the last Score Lab run (run it for every risk level to cover every stock); Stock Detail works the zone out from the stored history on the spot.
- **Click a stock to see it, not a table dump.** The drill-down opens with a plain-English **Verdict & fit summary** (two sentences: why the stock is Fit or No Fit, and where its best edge is), a **Score band performance** chart (win rate and average net result for 40-50 up to 80-100; bands with fewer than 5 trades are drawn faded) and a **Cumulative simulated return** chart (tuning trades against the unseen test trades). The score breakdown, the full band table and the trade-by-trade log sit behind **More Detail / Hide Detail**. The charts are plain inline SVG, so they work offline.
- **+ Research queue.** On Trade > Opportunities every row has a **+ Research** button. It adds the stock to a saved list and tests it in the background; the button turns into **✓ In Research** (press again to remove). Research > Score Lab shows the list as removable tags (`MFL x`, `EFERT x`, **Clear All**) above a results table. Queued stocks are tested on their own and never replace the main Score Lab report. After a full Score Lab run the queue is tested again with the new minimum score.
- The tab opens by testing every high-risk stock by itself. The stock list shows the Investing.com verdict (latest saved) and the app's own verdict side by side, and can be filtered and sorted STRONG BUY to STRONG SELL (or the reverse), by best record, or by today's score.
- The report shows whether higher scores gave better results, how that compares with entering on any day, and how many stocks that fitted the tuning part also passed the unseen part.
- Limits: signals are recomputed from stored daily bars (Investing.com's past verdicts were never saved); some days lack open/high/low and are judged on closes (marked ~); about three years per stock is thin; news is not tested. Demo data has no edge, so run it on the real data on the production machine.

## Watchlist: bookmark and alerts

On Trade > Opportunities, **Watch** bookmarks a stock for the selected profile (the old pill named "Watchlist", which meant "good set-up but no BUY verdict yet", is now **Waiting for BUY**). The **Watchlist (N)** pill next to All / Short-Term / Medium-Term / Long-Term shows only your bookmarks. Every minute the system compares each bookmarked stock with what it saw last time. It sends an alert when the verdict **rises to BUY or STRONG BUY**, or when the stock **newly reaches its entry zone** (a full-fit horizon set-up while the verdict is BUY or STRONG BUY). The first look at a new bookmark only records the state, so a stock that is already BUY does not alert at once; after a fall the next rise alerts again. The alert appears in the Timeline and as a phone push, and goes to WhatsApp when that profile has WhatsApp switched on and WAHA is set up.

## Phone push notifications

The mobile app can be told about every buy and sell of the profile it is logged in with (automatic or by hand), autopilot and guardrail actions, price alerts and system warnings, as real push messages through Firebase Cloud Messaging. A phone gets only the profiles it registered for. Setup: create a Firebase project, generate a service-account key, save it as `data\firebase-service-account.json`, run `pip install cryptography`, restart. Check it in **Settings > Autopilot Settings > Data & Alerts > Notifications > Phone push** (ready / not sending, registered phones, **Send test push**). The app's side is in `MOBILE_API.md` (`POST /push/register`). Without the key the app still works; phones then use the `/notifications` feed.

## Live portfolio strip (top of every page)
A slim strip (about a quarter of the screen) with six scorecards on the left (Net Value Now, Total Invested, Available Mock Cash, Total Profit, Total Loss, Realized Today) and an animated chart on the right: the last 5 trading days of **net value**, **total invested**, **total profit** and **total loss**. Today's bars are the live scorecard, the earlier days are rebuilt from your trades and cash ledger at each day's close (the same numbers as Money > Performance Chart; weekends are skipped).
- **Live:** the scorecards re-read every 5 seconds. A figure counts up or down to its new value, the card flashes green or red (a falling loss is green), the change floats up, and Net Value, Profit and Loss draw a faint live trend line. The badge reads **LIVE** while the market is open and quotes are less than 10 minutes old, **DELAYED** if they are older, **MARKET CLOSED** outside trading hours, and **DEMO DATA** in demo mode. It also shows when prices were last fetched and how many seconds ago the strip synced. Nothing is read while the browser tab is in the background.
- **Chart types:** Bar, Line, Combo and Donut, plus a tick box per series. Profit and loss use their own scale on the right so they stay readable next to a net value in millions.
- **Hide / Show:** **Hide** collapses the strip to a single live line (net value, invested, open profit or loss). The choice, the chart type and the ticked series are remembered in this browser.

## Menu layout

The top menu has five groups; pressing one opens the page you last used in it, and its pages show as small buttons underneath.

| Group | Pages |
|---|---|
| **Trade** | Opportunities, Stock Detail |
| **My Money** | Profiles & Buying, Portfolio & Trade History, Timeline, Ledger, Performance Chart |
| **Research** | Score Lab, Market Data (NCCPL) |
| **Settings** | Autopilot Settings (with its own sub-tabs), Data Sources, Mobile API |
| **Tutorial** | A searchable operator manual: daily workflow, data sources, scoring, horizons, Score Lab and Asad, risk and sizing, automation and alerts |

Data Sources (the old "URL Manager") is split into three small pages: Download engine, Source addresses, and Investing.com pages per stock.

## NCCPL daily XML folder (the recommended way)

NCCPL often refuses downloads made by programs, so the app can read a file that **your own scheduler** saves instead. Drop each day's XML (for example `NCCPL_FIPI_LIPI_20261205.xml`, about 6 PM) into the inbox folder:

- **Folder:** any folder on the computer that runs the app (a local path like `E:\NCCPL` or a network share like `\\server\share\nccpl`; the account running the app needs read access). Default: `data\nccpl_inbox` inside the app folder. Set it under Research > Market Data > Download & settings > **Daily XML folder**, or in the setting `nccpl_inbox_dir`.
- **Automatic, Monday to Friday:** only files named `NCCPL_FIPI_LIPI_YYYYMMDD*.xml` (for example `NCCPL_FIPI_LIPI_20261205.xml`) are picked up; other `.xml` files in the folder are ignored. The app scans the folder **when it starts**, then **Monday to Friday at 19:30 and 20:30 Pakistan time** (change the times under Research > Market Data (NCCPL) > Download & Settings > **Scan times**, or in the setting `nccpl_scan_times`), and whenever you press **Scan Folder Now**. A scan that was missed because the app was off runs once when it starts. Every **new or changed** file is read, **oldest first** (so a few days of files catch up in order; at most the newest 10 at once), and a file that has not been still for 10 seconds is left for the next minute. Each file is read once (remembered by name, time and size) and read again only if it changes. Upload the same day twice and the later file **replaces** that day (no duplicates). **Your files are never moved, renamed or deleted**; a file that cannot be read is reported on the Market Data page and in the Timeline, and a failed scan is retried after a few minutes. The panel shows the last scan and the next one. `python psx_cli.py nccpl inbox` reads the folder from the command line.
- **The day comes from the file's own date boxes** (the `Filters` of each tab), never from the file name or the clock. A file named `..._20261205` saved on Saturday that holds Friday's data is stored as Friday. A tab whose date boxes show a range, or a future day, is skipped with a note. Reading the same day again replaces it. **Sector tables keep the regular market only (`MARKET TYPE = REG`)**: `BNB` (bonds), futures and the total rows are not stored for the two *Sector Wise* tabs.
- **Tabs understood:** `FIPI Normal`, `FIPI Sector Wise`, `LIPI Normal`, `LIPI Sector Wise`, `FIPI`, `LIPI` (foreign and local investor flows). Tabs named VaR, MFS or UIN/Settlement in the same table layout are also read if you add them later (not yet tried on real files). The debt total under the debt rows of the `LIPI` summary is left out, like all debt figures.
- Safety: files over 20 MB, and XML that uses DOCTYPE/ENTITY, are refused. You can also pick an XML file by hand with **Import saved page**.

## NCCPL market data (Research > Market Data): direct download

Reads the one page [NCCPL Market Information](https://www.nccpl.com.pk/market-information), which holds every table, and saves what the app can use, **once per trading day, under the date the page shows** (never the computer's date):

- **VaR margin and haircut per stock** (futures such as `KEL-DEC` and index futures are left out). A stock with the top haircut (60) and no 26-week average is flagged **thin**: it hardly trades.
- **Foreign (FIPI) and local (LIPI) investor flows** by client type, by sector, and the summary. A blank client cell under a TOTAL row is that client's subtotal; GRAND-TOTAL is stored as client `ALL`. The debt sector, bonds (BNB) and futures (FUT) are kept apart from cash-market stock flows.
- **Margin financing (MFS) open position** per stock: the money financed and the share of the free float it makes up (a crowded stock can fall fast).
- **Settlement in investors' own accounts (UIN)**: the share of each stock's traded value that settled there (high means real holders, low means fast in-and-out trading). Government debt rows are left out.

The Market Data page shows the day's tables. The same figures appear in the **Score Lab** (an "NCCPL" column) and on **Stock Detail** ("Clearing house (NCCPL)"). **They are for information only: nothing buys or sells because of them yet.** One day is a snapshot; the figures become useful as days are saved.

- **Downloaded with Scrapling by default** (`pip install "scrapling[fetchers]"`, Python 3.10+; see requirements-scrapling.txt). Browser mode opens a hidden browser (run `scrapling install` once) and is for the case where the tables are filled in by JavaScript. "Built-in" is the other choice. Both wait 2 to 4 seconds between requests, only ever contact nccpl.com.pk over https, and pause 30 minutes if NCCPL says no (HTTP 403/429/503 or a challenge page). Neither tries to get past a challenge.
- Each table is found by its id on the page (for example `tab-var-margins-4`, `fipi-normal`, `mfs-open-position`, `sett-info-uin-wise`). The raw HTML of every fetch is kept in `data/nccpl_raw` (the newest as `market.html`, plus three dated copies); if a table is not read, send that file and the reader can be tuned.
- Use it: Research > Market Data > Download & settings > **Fetch now**, or `python psx_cli.py nccpl fetch` (also `status`, and `parse --file data/nccpl_raw/market.html`). The live check ("Live test" script) has an "NCCPL VaR margins" line.
- **Save once a day** (tick the box). NCCPL publishes after the close at an hour that is not fixed, so the app does not wait for one hour: on weekdays from 17:30 it opens the page; if the page still shows the previous day it asks again 30 minutes later, until 23:00; the first time a new day appears it saves it and stops for the day. On a holiday no new day appears, it gives up at 23:00 and writes one line to the Timeline. Leave it off until a manual fetch has read the tables correctly.
- Limits: only the day NCCPL shows by default is read (the last trading day); older days are not back-filled. Flow figures are market and sector totals, not per stock. Check NCCPL's terms before relying on automated downloads.

## Investing.com engine (built-in or Scrapling)
By default the app downloads Investing.com pages with its built-in engine (curl_cffi). The URL Manager tab has an
**Investing.com engine** panel where you can switch to [Scrapling](https://github.com/D4Vinci/Scrapling) instead.
It needs Python 3.10 or newer: `pip install -r requirements-scrapling.txt`. **HTTP** mode is a Chrome-like request; **Browser**
mode opens a hidden browser for pages that need JavaScript (run `scrapling install` once). Either engine waits 3 to 6 seconds
between pages, pauses for an hour when Investing.com says no (HTTP 403/429 or a challenge page), and never tries to get past a
challenge. **Test selected engine** checks one sample page without saving anything; **Update Investing.com signals now** reads
the technical page of the stocks you hold or watch (or the symbols you type) and stores their verdicts. Nothing runs by itself.
Command line: `python psx_cli.py investing-engine status|test|update [--engine scrapling --mode http] [--symbols OGDC,HBL]`.

## URL Manager (if a link stops working)
Open **Settings > Data Sources** (the old URL Manager). It lists every address the app reads (PSX index pages, screener, daily price
file, company page; Investing.com technical/news/components/index pages). Edit a URL, press **Save**, then **Test**
(runs the app's real parser and says what it found). **Reset** returns to the default. Only https addresses on
dps.psx.com.pk and investing.com are accepted, and placeholders such as `{code}`, `{slug}`, `{date}`, `{symbol}` must stay.

The second table on that page maps each PSX symbol to its Investing.com page. Paste the stock's Investing.com URL
(for example `https://www.investing.com/equities/oil---gas-dev-technical`) and press Save, then Test. **Auto-match all
index companies** retries the automatic matching. Filter "Held / watched and not verified" shows the stocks that matter first.

Last checked on 2026-11-27 from a normal browser: all default URLs return data. The old `/market-watch` page no
longer exists on PSX, so the app now uses `/screener` for the whole-market list.

## Auto-buy (Autopilot Settings > Auto-buy)
Set a spending limit (PKR), the maximum number of stocks, the risk level you accept, a minimum score and a **Max Score Cap** (default 85, 0 = no cap; Settings > Auto-Trading & Horizons, next to Minimum score). The cap keeps Auto-buy from chasing: a stock whose Auto-buy score is above it is skipped as already extended (the scan table says "above the cap" and a note counts them), so the buys happen in early momentum. The cap cannot be below the minimum score. **Score Lab guardrails in Auto-buy** (same panel): (1) *Only buy stocks that pass Score Lab (Fit) or have positive Test-part edge*, off by default: a shortlisted stock must be a Score Lab **Fit**, or show a positive average return over at least the minimum number of trades on its unseen test part; a stock with under 120 stored days or too few lab trades is skipped. The tick box *...except Long-Term KSE-30 / dividend value setups* (on by default) lets a Long-Term value setup through without a Fit. (2) *Skip stocks flagged Extended* (on by default): a stock whose Score Lab score today is over 80 while its 80-100 band lost money is deferred, and tried again next scan. Each skip is written in the scan table's Result column, for example "Skipped: Score 82.2 Extended \u2014 wait for 70-80 pullback" or "Skipped: not a Score Lab Fit and no positive test-part edge (...)", and the scan notes count them. The lab row is worked out fresh from the stored history for each shortlisted stock (kept 15 minutes) with the minimum score of your last Score Lab run. Turn it on and
the autopilot scans every discovered stock each cycle, checks the best 12 candidates on Investing.com, and buys those
with a fresh STRONG BUY and a high enough score, spread across the stocks and never above the limit or your "max
allocation per stock". Autopilot then manages them like any other position (max profit, max loss, STRONG SELL exit).
"Scan & buy now" runs it immediately. The score (0-100) rewards broad moving-average agreement, RSI between 45 and 65,
positive MACD, 20-day momentum and volatility, and penalises stocks already near their daily limit. It is a rule-based
ranking, not a forecast: it can't guarantee profit. All money is simulated.

Eight guards sit beside those settings (each is per profile, and 0 switches it off). Four stop it chasing a stock that has already
run, or opening a tiny position: **Highest RSI to buy** (default 70), **Biggest 20-day rise** (default 30%), **Biggest rise today**
(default 5%) and **Smallest purchase** (default PKR 20,000: what is left of the spending limit can be too small to be worth the
charges, so it is skipped). The other four: **Minimum daily turnover** (default PKR 10,000,000:
price x shares traded, averaged over the last 20 sessions; a penny stock can trade millions of shares and still be too thin to sell, so shares alone do not count; stocks that lack volume history are skipped), **Max stocks per sector** (default 2:
counts everything the profile holds, hand-bought stocks included, and a stock with no sector on record is not limited),
**Max new buys per day** (default 3) and **Stop buying after a loss of X%** (default off: stops buying for the day once
today's realized sales losses exceed X% of the profile's value). A scan says in its notes what each guard left out.

## Tiered Auto-buy: Low / Medium / High Risk pools
In **Settings > Auto-Trading & Horizons**, choose the risk level **All tiers: Low / Medium / High pools** (the default for a profile with no saved Auto-buy settings; a profile you already saved keeps its old choice). The robots' budget is split into three pools. The default split is **Cautious: 60% Low Risk / 30% Medium Risk / 10% High Risk**; presets Balanced (40 / 40 / 20) and Growth (25 / 45 / 30) are one click away, or type your own (they must add up to 100). A stock's tier is the risk rating the rest of the app shows (Safe = Low, Medium, High); a stock that is not rated yet is never bought in this mode.

| Pool | Allowed set-ups | Extra rules | Position size |
|---|---|---|---|
| **Low Risk** (60%) | Long-Term and Medium-Term | the usual Auto-buy rules | a stop-out costs **1.0%** of the profile's equity |
| **Medium Risk** (30%) | Medium-Term and Short-Term | Auto-buy score **72 or more** and institutions **net buyers** of the stock's sector in the NCCPL files (last 5 saved days); with no NCCPL data saved the stock is skipped | **1.0%** |
| **High Risk** (10%) | Short-Term only | a fresh **STRONG BUY**, **not** flagged *Extended*, average daily turnover of at least **PKR 10M**, a hard **-2.5%** stop | **0.5%** |

Size = equity x risk % / (entry - stop). The spend is also cut to what is left in that tier's pool, to the max allocation per stock, and to cash; a full pool skips its stocks (the scan table says why). The existing caps (20% High Risk, 25% per sector), the PSX Schedule of Charges and the WhatsApp alerts work as before. All numbers are editable in the same panel.

## Settings backup (Export / Import)
At the top of **Settings > Auto-Trading & Horizons**: **Export All Settings (.json)** downloads one file (`psx-settings-<profile>-<date>.json`) with the profile's Auto-Trading, Horizon, Asad Agent and Risk & Costs settings (guardrails, Auto-buy including the tier pools, Asad, agent watch, fees and volatility limits). **Import Settings (.json)** restores them after a confirmation and tells you what was applied and what was refused. The file holds **no passwords, tokens or keys**, and importing **never switches Auto-buy, Auto-sell or Asad on or off**. The Risk & Costs part is all-or-nothing: one invalid value and that part is left unchanged.

## Auto-sell, hand-over and the Timeline
In the Auto-buy panel, **Auto-buy** and **Auto-sell** are separate switches. With auto-sell ON the autopilot sells on your
max profit / max loss rules and on STRONG SELL. With it OFF it never sells; it only records an ALERT. **Hand everything over**
turns on both, enables autopilot, and lets it manage positions you bought by hand too.

The **Timeline** tab shows, per profile, a live "right now" panel (what is switched on, what is running, next check) and a
dated tree of everything: what you did, each autopilot cycle (what it checked, why it acted or didn't, the trades it made),
guardrail sells, WhatsApp messages and system events such as market-data refreshes or Investing.com limiting requests.
Filters: Everything / What I did / What the autopilot did / System / Trades only.

## Ledger
Tab **Ledger**: one line for every movement of a profile's cash with a running balance: starting capital, cash added or
withdrawn, each purchase and sale, and each commission on its own line. A check confirms the ledger balance equals the
profile's cash. Filters: All / Buys & sells / Fees / Cash in-out. **Download CSV** exports the whole ledger. **Add cash**
and **Withdraw cash** change the capital base (so a deposit is not counted as profit). Databases from before the ledger
existed are rebuilt automatically from the trade history on first start.

## Mobile app
The dashboard's **Mobile API** tab lists every endpoint with examples, creates tokens (view only, view and trade, or **trade manual stocks only** for an outside agent) and downloads an OpenAPI file. See also MOBILE_API.md. Covers profiles, dashboard, holdings, trades, ledger, stock search, order preview, BUY/SELL orders (trade token, retry-safe with a client_id), price orders (buy or sell when a level is reached) and notifications.

## Day start and day end message

Autopilot Settings > Data & Alerts > Notifications > **Day start & day end message**. Two switches (both on by default), each with its own time (09:30 and 15:30).

- **One message for all profiles**, sent to every switched-on WhatsApp recipient. Per profile: cash, money in stocks (with the number of positions) and the total. The last block adds the totals for all profiles.
- **Day end** adds, per profile: today's result in PKR and %, trades made today (buys, sells, realized profit) and the overall result since the profile started.
- Today's result compares the value at the start snapshot with the value now. Cash you add or take out during the day is not counted as profit or loss.
- Sent on **trading days only**: the weekday must have market hours and the date must not be in the holidays list (Settings > market hours).
- Each message goes out **once a day**. If the app was off at the exact time it is sent when the app is back (day start until the end time, day end for 3 hours). A failed send is not marked as sent: it retries every 5 minutes and shows an alert on the Timeline.
- A snapshot is saved at the start time even when the day-start message is switched off, so the day-end message can still show today's result. If the start was missed by more than 30 minutes the day-end message says "Today since HH:MM", or "not available" when there is no snapshot.
- **Preview** buttons show the text without sending. **Send now (test)** sends a real message marked "(Test send)" and does not count as the day's message.
- Prices are refreshed just before each message is built. Simulated money only, not investment advice.

## Today's range (Portfolio Monitor)

Each holding in **Portfolio Monitor** has a **Today's range** column, so you can see where the price can go today before deciding to sell.

- **Limit**: the lowest and highest price PSX allows today (its circuit breaker). PSX fixes it at the open from yesterday's closing price, so it does not change during the day. Read from the PSX company page.
- **Day**: the lowest and highest price traded so far today.
- The bar runs from the lower to the upper limit. The grey part is the day's range so far, the blue marker is the price now, and the black tick is your average cost.
- A one-line summary says whether the price is at the upper or lower limit, near today's high or low, or in the middle.
- It also shows how far the price is from each limit, and whether the profile's **profit target** and **loss limit** (Max profit and Max loss, measured from your average cost) are inside today's limit. A target outside the limit cannot trigger today.
- The column fills in a moment after the table appears, because the PSX pages are read one stock at a time (cached for 20 minutes while the market is open). If PSX does not answer, the cell says so and nothing is guessed.
- Simulated money. This is information, not investment advice.

## WhatsApp recipients
Autopilot Settings > Data & Alerts > Notifications > **Who receives messages** is a list of numbers and groups. Each has a switch (on = gets
messages, off = kept in the list but skipped), a **Test** button that messages only that recipient, and **Remove**.
Add a number (03001234567 or 923001234567) or a group (paste its invite link and press Find group, or pick it from the
groups your WAHA account is in). Each profile with "WhatsApp each cycle" on sends its own message, so with two such
profiles every recipient gets two messages per cycle; the list tells you when that is the case. The single number and
group fields of older versions are moved into this list automatically on first start.

## Keep winners while Investing.com still says STRONG BUY
Under Max profit / Max loss in the Autopilot panel:
- **At max profit, keep the stock while Investing.com still says STRONG BUY** (off by default). When profit reaches
  Max profit and the fresh Investing.com verdict is STRONG BUY, the stock is kept. It is sold on the next check where
  the verdict is no longer STRONG BUY (or no fresh Investing.com verdict is available).
- **Then sell if profit falls this many points below its high** (default 3). Once a stock is being kept past its target,
  the app remembers the highest profit it reached and sells if profit falls that many points below it, even if the
  verdict is still STRONG BUY, so a long run is not given back. Max loss still applies as before.
- Everything is shown in the Timeline ("kept: still STRONG BUY ...", "Gain protection: ...").
- With auto-sell off, none of this sells anything; you still get an alert when it would have sold.

## Range guide (day range and 52-week range)
Under the limits, type a stock (or pick one you hold) and press **Show ranges**. It reads the day range and 52-week
range from the PSX company page (Investing.com if PSX has none, then our stored closing prices for the 52-week range)
and draws them with your stop and target prices, your average cost and the current price. It tells you whether your
target is above the 52-week high, whether your stop is below the 52-week low, and whether the stop is smaller than two
days of normal movement for that stock. Two buttons fill the boxes with the 52-week-high profit and 52-week-low loss
reference points (press Save to apply). The picture updates as you edit the numbers. These are reference points from
past prices, not a forecast.


## Autopilot Settings

The menu has four tabs, and each opens with a small **? Guide** link (click it for what the tab does, how to set it up and what to know):
**Auto-Trading & Horizons** (the Autopilot rules and sell limits, the Auto-buy scanner, the horizon plans and the caps), **Asad Agent**, **Risk & Costs**, and **Data & Alerts** (data health, the history backfill and the WhatsApp / mobile notifications). Links and old names such as `auto:buy` still land on the right tab.

## Horizons, the unified pipeline and the history backfill

**One primary horizon per stock.** Every stock gets the one holding horizon it fits best, with the exit plan that goes with it. Where a stock fits more than one, the rarest fit wins (Long, then Medium, then Short); the rest are listed as "also fits". A stock that fits none gets the Short-Term plan, marked **early** (a partial fit).

| Horizon | Fits when | Target | Stop |
|---|---|---|---|
| **Short-Term** (2-10 day swing) | an active technical trigger today: **Breakout + High Vol** (up on 2x its usual volume), **Pullback in Uptrend** (down on the day while most moving averages still say buy), a **MACD cross**, or an **RSI bounce** (RSI under 40 and turning up). Only when none of these fired is the stock labelled **Short-Term (early)** | +6% | -2.5%, or 1.5 x the 20-day average range, kept between 2.5% and 4% |
| **Medium-Term** (2-8 week positional) | price above its 50-day average, **RSI 50 to 70**, and either institutions net buying the sector over the last 1-5 saved NCCPL days **or** a 20-day price gain over 5%. No 15 saved NCCPL days are needed while the history builds | +15% | trailing 5% below the highest price since the buy |
| **Long-Term** (3+ month core) | a quality reason (**KSE-30 member**, **dividend yield 6% or more**, or **P/E above 0 and up to 10** from the PSX company page) **and** price above the 200-day average (the 50-day average while fewer than 200 days are stored). Foreign buying is no longer required | +25% | trailing 8% below the highest price since the buy |

**Horizon badges follow the verdict.** A green Short-, Medium- or Long-Term badge appears only while the stock's verdict is **BUY or STRONG BUY**. A stock that fits a horizon but is NEUTRAL, SELL or has no verdict yet gets a muted gray **Watchlist** badge instead (**Watchlist (Value)** for a Long-Term fit such as a KSE-30 value stock, **Watchlist (Trend)** for Medium, **Watchlist (Swing)** for Short, plain **Watchlist** when no trigger fired). It keeps its entry, target and stop (what it would be if bought) and counts under the new **Watchlist** pill, not under Short/Medium/Long; the Stock Detail cards say "Watchlist: wait for BUY" until the verdict turns. When the verdict becomes BUY the real horizon badge returns.

Yield and P/E come from the PSX company page, which is read when a stock is opened and, in the background, for three stocks a minute (KSE-30 first), so Long-Term can see them without anyone opening Stock Detail. A KSE-30 member qualifies without it.

Every number can be changed per profile in **Auto-Trading & Horizons > Horizons** (empty = the default above). Nothing here is a forecast: it is read from stored prices, the NCCPL sector flow files and the PSX company page.

**Where you see it.**
- **Trade > Opportunities**: pills **All / Short-Term / Medium-Term / Long-Term** (with counts). Every risk group (Safe Saving, Medium Risk, High Risk) uses the same eight columns: *Stock & sector* (with the Shariah badge) | *Price & change* | *Liquidity (PKR)* (daily turnover, shares, volume against average) | *Smart money (NCCPL)* | *Horizon & setup reason* | *Entry / sell / stop* | *Score & verdict* | *Actions*. Click a row for the drawer (why this horizon, the exit plan, reward/risk, a Buy button). The macro strip's **PSX DIV 20** card reads the index from the PSX data portal **home page** (`dps.psx.com.pk`, the `PSXDIV20` panel with the level, the change and its own "as of" time) because Investing.com has no page for it; the portal's `timeseries` URLs do not exist for indices. The same page is the fallback for KSE-100, KSE-30, KMI-30, KSE All Share and KMI All Shares when Investing.com is blocked, and every index card shows the time of its reading.
- **Trade > Stock Detail**: opening a stock (from Opportunities, the Top 10 or the search box) switches to this sub-tab, which then shows only that stock, with a *Top 10 and my stocks* back button; the address bar keeps `#stk/SYMBOL`, so a reload returns to the same page. Three side-by-side cards (**Short-Term Setup**, **Medium-Term Trend**, **Long-Term Fundamentals**), each with its status (set-up ready or watching), why, the **buy trigger**, the **sell target** and the **stop-loss or trailing stop**. **Buy with this plan** opens the ticket with that horizon's levels. The Top-10 rows and drawers show the same badge and levels.
- **Buy window**: shows the suggested horizon and **Use the ... plan**; a bought position keeps its horizon, target, stop, trailing percent and highest price.
- **My Money > Portfolio & Trade History**: each holding shows its **Horizon** tag, the **active stop** (a trailing stop follows the highest price), the **target** and a live **Exit status** pill: *Hold - Trend Intact*, *Hold - Trend Weak* (price under the 20-day average for Short, the 50-day for Medium and Long; the stop and target still apply), *Near Target* (85% of the way from the entry to the target), *Target Reached* or *Stop Triggered*. A position bought before horizons existed has a **Set plan** button. **Profiles & Buying** no longer has its own purchasing desk: every buy goes through the guarded ticket.

**One sequential pipeline.** Each autopilot cycle runs: exits first (guardrails, horizon exits, STRONG SELL), then **1. Scanner** (PSX prices and indicators, the Investing.com verdict, NCCPL sector flow; liquidity floor, risk limits and the usual filters), **2. Asad back-test validation** (the PyBroker engine must say BUY with a track-record score above the minimum; switch it off with *Asad must validate each buy*; without the engine installed the buy goes ahead and the Timeline says so), **3. Auto-trader** (sized inside the budget and the caps, saved with its horizon plan). From then on the autopilot sells it at the target, or when the price falls to the stop or trailing stop. Auto-buy and Asad both buy through the same code. The Auto-buy tab shows the three stages and the last scan's counts (looked at / passed / checked / approved / bought).

**Portfolio caps** (shares of the combined Auto-buy + Asad budget, counting what the robots already hold; 0 switches one off): at most **20%** in High Risk stocks and at most **25%** in any one sector. A buy that would pass a cap is cut down to what fits, or skipped. A stock with no sector on record is not held to the sector cap. Watchlist buys carry a plan but skip the turnover floor and the caps.

**Which sales the plan makes.** The horizon plan sells only positions the autopilot may sell: the stock must have been bought by a robot, or handed over (*manage hand-bought stocks* on), and **Auto-sell** must be on. Otherwise you get one Timeline alert and decide yourself. A quote older than 20 minutes never sells. A horizon-managed holding skips the profile's max-profit guardrail (the plan has the target); the max-loss guardrail still applies.

**History backfill (Settings > Data & Alerts).** Score Lab and Asad's back-tests need at least 120 stored days per stock (the backfill aims for 200 so the 200-day average is available too); the daily PSX files add one day at a time, so a new install starts short and shows "NO EDGE". The backfill asks the PSX data portal (`dps.psx.com.pk/timeseries/eod/<SYMBOL>`) once per stock for its whole daily history and merges it with what is stored: official bars are never replaced, a missing day is added, the older prices are scaled to meet the stored ones, and a bonus or split cliff in the portal's as-traded prices is smoothed away (a bonus under about 9% cannot be told from a normal move and is left alone). It keeps up to 400 days per stock (250-780, your choice), runs once a day for stocks under 200 days when *Fetch once a day* is on, and has two buttons: **Backfill stocks that are short** and **Backfill every stock**. API: `GET`/`POST /api/history/backfill`. The portal's answer format was written from its public description and could not be checked from where this was built, so the first run on your machine decides: if a stock fails, Data & Alerts shows the reason and nothing else is touched.

New and changed endpoints: `GET /api/horizon/<symbol>?profile_id=`, `POST /api/holdings/plan` (`{profile_id, symbol, horizon?}`), `GET /api/pipeline/<profile_id>`, `POST /api/orders` accepts `horizon` and `trail`, `/api/opportunities?profile_id=` and `/api/stocks/top` carry `hz`, and the mobile holdings answer carries `horizon`, `trail_pct`, `exit_status`, `exit_label`. Auto-buy config: `min_turnover` (replaces `min_avg_volume`), `max_high_risk_pct`, `max_sector_pct`, `horizons`, `validate`, `hz_<horizon>_target|stop|trail`.

## Stock Detail: top 10 and my stocks

The Stock Detail tab opens with one list panel, then the full page for whichever stock you pick (click a row, or press **Details**; **Buy** opens the buy window).

- **Top 10 stocks**, with five rankings: **Best set-ups** (the default), **Speculative / Low Vol**, **Most traded**, **Top gainers** and **Top losers** (the last three use the latest PSX session and show the same dynamic risk tier). A "you own" tag marks stocks you already hold in the selected profile. A profile set to Islamic-only sees Islamic stocks only. The two scored lists are cached for 5 minutes. For learning only: nothing buys or sells because of them.
  - **Liquidity floor.** Turnover = price x volume of the latest session. A stock under **PKR 5 million** is not a "best set-up"; it goes to **Speculative / Low Vol** (only if it traded at all). SELL-signal stocks are left out of both.
  - **Risk tiers** (replace the old fixed label): **High Risk** = turnover under PKR 10M, or 20-day volatility at or above the *High risk from* setting (default 2.5% a day); **Low Risk** = turnover over PKR 50M and 20-day volatility under the *Low volatility below* setting (default 1.5%); **Medium Risk** = everything else. A stock with fewer than 21 days of prices can never be Low Risk. Hover the pill for the reason. (Portfolio and auto-buy keep using their own risk rating from Settings.)
  - **Blended score (0-100) = 65% technicals + 20% liquidity + 15% NCCPL sector flow.** Technicals are the auto-buy score without its volatility part (moving-average agreement, RSI, MACD, 20-day momentum, and the "do not chase a stock already up 5% today" penalty) scaled to 100. Liquidity is half turnover (0 points at PKR 5M, 100 at PKR 200M, log scale) and half relative volume (today's volume against its 20-day average: 0 points at 0.5x, 100 at 2x). Sector flow is the stock's sector's 5-day institutional net PKR against the biggest sector move (50 = no net buying or selling; with no NCCPL data saved it stays at a neutral 50). Hover the score for the breakdown.
  - **NCCPL sector flow.** From the FIPI / LIPI *Sector Wise* tables (the daily XML folder, see above), **regular market only (MARKET TYPE = REG)**: futures (FUT), NDM, GEM, the debt market (BNB, sector S0036) and TOTAL / GRAND-TOTAL rows are left out. *Institutions* = mutual funds + foreign corporates + banks/DFIs + insurance companies; *retail* = individuals; net = bought minus sold in PKR, summed over the **newest 5 saved trading days** (fewer while history builds: the screen says "1/5 d"). A stock's PSX sector (the code in the PSX market summary, e.g. 0804 = Cement) is matched to the NCCPL sector; PSX sectors without their own NCCPL line (automobile, pharma, refinery, insurance and so on) use NCCPL's "All other Sectors".
  - **Market pulse strip** above the table: KSE-100 trend (share of the KSE-100 stocks trading above their own 20-day average: 60% or more = Uptrend, 40% or less = Downtrend, between = Sideways; plus the index level when known), the sector with the biggest institutional net inflow, and one plain tip chosen by those two facts.
  - **Table** (7 columns): stock & sector pill; price with change below; turnover with volume and relative volume below; the sector's 5-day institutional net PKR (green/red); the setup reason (20MA Breakout + Vol, MACD Cross, RSI Bounce, Trend + Volume, Uptrend Intact, Momentum Build); risk pill, verdict and score; Details / Buy. **Click a row** to open its drawer: a 3-bullet "why buy" thesis, institutions against retail bars for the sector, and a suggested **stop-loss = 1.5 x the 20-day average daily range** (kept between 2% and 7.5%; from stored highs and lows, or closing prices when those are missing) with the price it means.
- **My stocks** is the last tab of the same strip (so you no longer scroll down to it): everything you have bought in the selected profile, largest first, with shares, average cost, price, value, profit or loss, the **stop / target** saved with each position, risk tier and verdict. The tab shows how many stocks you hold.
- **Setup reason** is one short label, the first rule that fits: **Breakout + High Vol** (up today on 2x its usual volume or more), **Oversold Bounce** (RSI under 40 and turning up), **Pullback in Uptrend** (down today while most moving averages still say buy), **Quiet Accumulation** (the sector's NCCPL 5-day institutional flow score is 65 or more while the stock's own volume is below its average), then 20MA Breakout, MACD Cross, Uptrend Intact, Momentum Build, Early Set-up.

### Guided trade ticket (the Buy window)

**Buy** (with **Now** selected) opens a ticket instead of a bare share box. Nothing is ordered until you press **Buy now**.

- **Entry** is the price now. **Stop-loss** starts at 1.5 x the stock's 20-day average daily range below the entry (kept between 2% and 7.5%), and shows the exact PKR you lose if it is hit. **Target** starts at 2 x the stop distance above the entry, with the **2.0:1 Reward/Risk** badge. Type a price or a percentage in any of the four boxes to use your own; **Reset to automatic** goes back.
- **Position size** (the 1% rule, from your total equity = cash + the market value of everything you hold): **0.5% Risk (Safe)**, **1.0% Risk (Standard)** and **2.0% Risk (Aggressive)**. Shares = floor(equity x risk% / (entry - stop)), cut to what your cash can pay for with the charges (the button says "cash limit"). Or type your own number of shares. The ticket shows the **total order value**, the **max loss at the stop** and the gain at the target. The max loss leaves out the buy and sell charges.
- **Pre-trade coach** (warnings only, never a refusal, except that you cannot buy with cash you do not have): the KSE-100 is in a downtrend ("Weak market: consider 0.5% risk"); the stock is High Risk; the trade would take its sector above 30% of everything you have invested (skipped when nothing else is invested); the reward is under 1.5x the risk; more than 2% of your money is at risk; or the stock would pass the profile's per-stock limit.
- **Save this stop-loss and target** (ticked by default) stores both with the position. **My Money** and **My stocks** show them with how far the price is from each. When the price reaches one, the Timeline gets one alert (the phone feed and push pick it up); **nothing is sold for you**. Buying more of the same stock with a new ticket replaces the levels and re-arms the alert; buying with the box unticked keeps the old ones. The mobile `holdings` answer carries `stop`, `target`, `stop_pct`, `target_pct`, `loss_at_stop`, `gain_at_target` and `levels_state`.
- API: `GET /api/ticket/<symbol>?profile_id=&risk_pct=|shares=&stop=&target=` returns the whole plan; `POST /api/orders` accepts `stop` and `target` (PKR) with a BUY.
- All simulated money, for learning; none of this is investment advice.

## Portfolio: holdings by risk

Portfolio Monitor groups what you hold into **High risk**, **Mid risk**, **Low risk** and **Not rated yet**, riskiest first, with a bar showing how the invested value splits between them. The tier comes from how much the stock's price swings from day to day (the thresholds are in Autopilot Settings > Risk & Costs, default 1.5% and 2.5%), and a low-risk stock must also be in the KSE-30 or PSX Dividend 20. Under each stock you see its daily swing, its share of the whole portfolio, and an "over limit" tag when it is bigger than your Max allocation per stock. A stock with fewer than about 21 days of history is Not rated yet. The tier describes the stock, not the size of the position.

## Data problems alert box

When the app cannot get data it shows an alert box at the top of every page, and the same list under Autopilot Settings > Data & Alerts. Each alert says what happened, what it affects and what to do, and **Retry now** tries the failed fetches again. It covers: live prices or the daily market refresh from PSX failing or going stale, Investing.com unreachable or limiting requests (and that auto-buy is paused because of it), PSX daily price files that could not be downloaded, holdings with no live price or no Investing.com page, a failed auto-buy scan or autopilot cycle, a WhatsApp (WAHA) message that was not accepted, and the agent being unavailable or unable to check a stock. A failure is shown until the next fetch of that kind works; a failure that nothing has retried for 24 hours is dropped.

## Asad, the agent (optional)

Asad is the app's analyst agent. He is off until you ask for him. By himself he only gives an opinion about one stock; he trades only when you give him money of his own (next section).

**The engine under Asad: PyBroker** ([edtechre/pybroker](https://github.com/edtechre/pybroker), Apache 2.0 with Commons Clause). It back-tests a simple rule on the stock's own stored daily history, after PSX fees, and reports how that rule would have done: return, worst fall, win rate, profit factor, and the most recent trades. Rules: 10/30-day trend crossover, 20-day breakout, and buying a dip in an uptrend. "Auto" tries all three and shows the one with the best track record. He needs at least 120 stored days of a stock; the newest 40 days (or 30% of the history, whichever is more) are kept unseen and checked separately.

### Asad invests with his own budget

Autopilot Settings > **Asad Agent** > **Asad invests for me**. Tick **Let Asad invest**, enter **Money for Asad (PKR)** and **Most stocks at once**, press Save. That also switches the profile's autopilot on, because the autopilot cycle is what runs him. **Run Asad now** makes him check the market straight away.

- **Auto-buy and Asad work at the same time**, in the same autopilot cycle, each with its **own budget and its own stocks**. A stock Auto-buy bought never uses up Asad's money or places, and the other way round. Stocks you bought by hand belong to neither.
- **The two budgets share the profile's money.** Together they cannot be more than the profile is worth (cash plus the value of the stocks). The app refuses to save if they are, and says by how much. A bar under both Auto-buy and Asad shows the split: Auto-buy, Asad and not assigned. A profile that does not use Asad behaves exactly as before.
- **How he buys:** he takes the market's best technical set-ups that are not held, not in cooldown, not at the circuit limit and not bought today (Shariah-only profiles get Islamic stocks only), tests a rule on each one's own price history (fees included), and buys those where the rule says **buy now** and the track-record score is at least 50, best score first. The money is split between the picks, never more than the profile's Max allocation per stock.
- **How he sells:** only the stocks he bought, when his rule turns to **sell**. The profile's **Max profit**, **Max loss** and the Investing.com **STRONG SELL** exit still apply to every stock he holds, so he cannot keep a loser past your limit. After any automated sale the stock is in cooldown as usual.
- **Who manages what** is shown in Portfolio Monitor: every stock is tagged **Auto-buy**, **Asad** or **Manual**, and a strip above the table gives each manager's stocks, value and budget. Trade history has an **ASAD** source (filterable). The Timeline shows "Asad: bought 2, sold 1". The mobile API's holdings carry `owner` (`auto`, `asad` or `manual`) and trades can have source `ASAD`.
- **Honest limits:** his opinion comes from past daily prices and is not a forecast. A rule that worked before may not work next month. Simulated money only, not investment advice.

**Install and other uses**

- **Install** (needs Python 3.11 or newer; it is a large download): `bat\install_agents.bat`, or `control.bat` option G. Restart the app afterwards.
- **Already running on an older Python?** Install Python 3.11 or newer next to it, then run `bat\rebuild_venv.bat` (or `control.bat` option V). It stops the app, moves the old `.venv` aside as `.venv_old`, builds a new one with the newest Python 3.11+ it finds, installs the app packages and PyBroker, and puts the old environment back if anything fails. To force one Python, pass its path (`bat\rebuild_venv.bat "C:\Path\To\python.exe"`) or put the path on the first line of `bat\python.txt`. Python 3.15 was tested with every package this app and PyBroker need.
- **Review my stocks (advice only):** Autopilot Settings > Asad Agent, second panel. Choose **My whole portfolio** (every stock you hold now and any you buy later) or **Only stocks I choose** (tick them in the list of everything you hold, each shown with its risk tier), then press **Save & review now**. Each watched stock gets Supports, Neutral or Concern, with the reasons behind a "Why?" link, and the answer also shows in the Agent column of the Portfolio. The agent re-checks about twice a day and when you buy a new stock it is watching. A Concern (the rule would sell) is written to the Timeline and the alert box. It is advice only: the agent never sells or buys.
- **Try it on any stock:** the same page, "Ask Asad about any stock".
- **Use it before auto-buy:** Auto-buy panel, "Extra check before buying". A stock is bought only when Investing.com says STRONG BUY and the agent also agrees (BUY, or HOLD, with a score at or above your minimum). If the agent cannot answer, the stock is skipped, never bought.

Limits: the app stores daily closes only, so open/high/low are treated as the close. Past results do not predict the future. The score is a plain formula on the track record, not a forecast. With fewer than 120 stored days the agent refuses to answer.

Adding another agent means one new file in `psx_app/agents/` that subclasses `Agent` and is registered in `__init__.py`.

## Symbol catalog (PSX code vs Investing.com page)

PSX and Investing.com often use different codes for the same company (DINT on PSX is DNTX on Investing.com, page `din-textile`). The app keeps a catalog of what is known:

- `psx_app/symbol_catalog.json` is the curated list that ships with the app. Add a line per company: `"DINT": {"slug": "din-textile", "ticker": "DNTX", "name": "Din Textile Mills Ltd"}`.
- `data/symbol_catalog.json` is filled in by the app on this computer: every page you set by hand, and every page confirmed against the company name, with the Investing.com code. It survives a database reset.
- Order of lookup for a stock: the page already set, then the catalog, then matching by name and price, then a guess from the company name (checked on the first fetch, dropped if the page does not exist or belongs to another company).
- URL Manager > "Investing.com page for each stock" has **Export catalog** and **Import catalog**, so a list can be moved to another computer or edited in bulk.
- A stock with no Investing.com page at all is remembered for a day: it is logged once, and the auto-buy scan no longer gives it a shortlist place.

## Stock Detail page

Opportunities > **details** next to a symbol, or the **Stock Detail** tab, shows one stock on one page:

- **Price:** live price, day range, 52-week range, circuit breaker, bid/ask, volume (PSX company page).
- **Performance:** 1 week to 1 year and year-to-date from your stored closing prices, worst fall from a peak, daily swing, and PSX's own 1-year and year-to-date change.
- **Technical:** the Investing.com verdict (RSI, MACD, moving-average tally) when available, plus trend, 20/50/200-day averages and 20-day support/resistance from your stored prices.
- **Fundamental:** P/E, market value, free float, annual and quarterly sales/profit/EPS, margins, payouts, and a checklist of good / watch / concern facts. The checklist is plain rules on the numbers, not a rating or forecast.
- **Upside:** the blurred "Upside" column on Investing.com is an InvestingPro (paid) fair-value estimate and cannot be read. The page shows room to the 52-week high instead, which is a price level, not a forecast.

The PSX page is read at most once every 6 hours per stock (Refresh data forces it). If PSX is unreachable the last saved copy is shown with a note.
