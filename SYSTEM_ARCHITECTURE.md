# SYSTEM_ARCHITECTURE.md

> **Read this file first.** It is written so that an AI assistant (or a new developer) can understand the whole codebase and its business logic from this single document. Tables, endpoint lists and the module map are generated from the code; formulas and constants are copied from the modules that own them (the module is named next to each one, so you can confirm it).

## 1. What the system is

**PSX Smart Advisor & Autopilot Simulator**: a single-user web application for the **Pakistan Stock Exchange (PSX)**. It discovers the listed stocks, scores them, suggests a holding horizon with entry / target / stop levels, and can buy and sell with **simulated money only** through *profiles* (separate paper accounts). It never connects to a real broker. Everything is educational and **not investment advice**; the pages and messages say so.

Core ideas:

1. **Data in**: PSX Data Portal (prices, history, index membership, fundamentals), Investing.com (technical verdicts), NCCPL (institutional flows, margin data).
2. **Judgement**: indicators give a verdict; a blended score ranks stocks; a *horizon engine* gives each stock one primary horizon and an exit plan; the **Score Lab** back-tests a daily score on each stock's own history and says whether it *fits*.
3. **Action**: manual buying through a guided ticket, or the unattended pipeline *Scanner -> Asad (PyBroker) validation -> Auto-trader with horizon exits*.
4. **Reach**: Timeline, WhatsApp (WAHA), Firebase push, a token-secured mobile API, price alerts / price orders / watchlist alerts.

Hard rules that hold everywhere:

* **Money is integer paisa** (1 PKR = 100 paisa) in the database and in all arithmetic (`util.to_p`, `util.pkr`). Floats are only for display and for percentages.
* Simulated money only; no real order is ever sent.
* One running instance per data folder (`instance.py`, an OS file lock).
* Time zone is `Asia/Karachi` (`config.TZ`). Market windows come from settings (Mon-Thu 09:15-15:30, Fri 09:15-12:00 and 14:30-16:30 PKT by default; weekends closed).

## 2. Tech stack

| Layer | Choice |
|---|---|
| Language | Python 3.9 to 3.15 (the code must stay compatible with all of them; the PyBroker agent needs 3.11+ and is skipped on older versions) |
| Web | Flask >= 3.0, served by `waitress` with `--prod` (Flask's own server otherwise); Jinja only renders the login page and one HTML shell |
| Scheduling | APScheduler 3.x `BackgroundScheduler`: one 60-second `tick` job |
| Storage | SQLite (WAL mode, short-lived connections) in `psx_autopilot.db`, plus per-stock XML history in `data/history/<SYMBOL>.xml`, signal snapshots, news and caches under `data/` |
| Scraping | `requests`, `beautifulsoup4`; `curl_cffi` (browser impersonation) for Investing.com; optional Scrapling for Investing.com and NCCPL |
| Crypto | `cryptography` (RS256 JWT for Firebase Cloud Messaging) |
| Optional agent | `lib-pybroker>=2.0` (back-testing engine used by Asad) |
| Front end | One file, `psx_app/templates/index.html`: vanilla JavaScript, inline SVG charts, light theme, no build step, no framework, no CDN |
| Tests | `unittest`-style classes in `tests/test_core.py` (run with `pytest` or `python -m unittest discover -s tests -t .`) on Python 3.9, 3.13 and 3.15 |

Environment variables: `PSX_HOME` (data root; defaults to the project folder), `PSX_DEMO=1` (synthetic `DEMxx` universe, no network), `PSX_HOST`, `PSX_PORT`, `PSX_HTTPS=1` (secure cookies behind an HTTPS proxy).

Run it: `python psx_cli.py serve [--host 127.0.0.1] [--port 5000] [--prod]`. Other CLI commands: `check` (offline self-test), `selftest` (live connectivity), `discover`, `signal SYMBOL`, `backtest`, `run-cycle PROFILE_ID`, `set-password`, `score-lab run|stock`, `nccpl ...`, `investing-engine ...`, `parse-file`.

## 3. Directory structure

```
.
|-- psx_cli.py                    command-line entry point (serve, check, discover, backtest, score-lab, nccpl ...)
|-- psx_app/                      the application package (module map in section 4)
|   |-- templates/index.html      the whole dashboard (HTML + CSS + JS); login.html is the login page
|   |-- agents/                   optional agents: base.py, pybroker_agent.py (Asad's engine), watch.py (agent watch)
|   `-- symbol_catalog.json       curated PSX symbol -> Investing.com page list shipped with the app
|-- tests/                        test_core.py (all tests), fixtures.py, fixtures/ and data/ samples
|-- data/                         runtime data: history/ (per-stock XML bars), signals/, news/, cache/, nccpl_inbox/, nccpl_raw/, uploads, firebase-service-account.json
|-- psx_autopilot.db              SQLite database (created on first start)
|-- README.md                     user manual and setup
|-- SYSTEM_ARCHITECTURE.md        this file
|-- MOBILE_API.md                 mobile API guide
|-- PSX-Manual-Agent-Spec.md      spec of the outside "PSX Agent" token scope
|-- psx_smart_advisor_autopilot_requirements.md   the original requirements
`-- requirements*.txt             core / optional agent / optional scrapling dependencies
```

## 4. Module map (`psx_app/`)

| Module | Role |
|---|---|
| `psx_app/agents/__init__.py` | Registry of optional agents. To add one: write a class in this package that derives from base.Agent and list it below. |
| `psx_app/agents/base.py` | Optional "agents": extra analysts the user can switch on. An agent only ever gives an opinion about one stock; it never places an order. Where the user turns one on, the opinion is shown in the Agent lab and can be used as an... |
| `psx_app/agents/pybroker_agent.py` | PyBroker agent (https://github.com/edtechre/pybroker, package lib-pybroker). |
| `psx_app/agents/watch.py` | Agent watch: an optional agent keeps an eye on the stocks you hold. |
| `psx_app/asad.py` | Asad: the agent that invests on its own, with its own budget, next to Auto-buy. |
| `psx_app/auto_learner.py` | Closed-loop Self-Learning Auto-Trading Engine (Contextual Bandit strategy weighting + Fee-Aware Edge + Adaptive Exits + AI Tuning Log). |
| `psx_app/autopilot.py` | Autopilot cycle: guardrails first, then technical exits, then technical entries. |
| `psx_app/backtest.py` | Lightweight pure-Python historical backtester for PSX OHLCV bars. |
| `psx_app/backup.py` | Settings backup: every Auto-Trading, Horizon, Asad, agent-watch and Risk & Costs parameter of one profile in one portable JSON file. |
| `psx_app/charges.py` | Exact trading charges for a ready-market trade, itemised the way a contract note shows them. |
| `psx_app/classify.py` | Risk tiers and Shariah tagging. Index membership is a gate, volatility decides the tier. |
| `psx_app/config.py` | Paths, constants and default settings. |
| `psx_app/dayscore.py` | Daily short-term score and its backtest ("Score Lab"). Read-only: nothing here places or changes an order. |
| `psx_app/db.py` | SQLite access (WAL mode, short-lived connections, integer-paisa money). |
| `psx_app/demo.py` | Synthetic data for PSX_DEMO=1. Clearly fake symbols (DEMxx); never mixed with live data. |
| `psx_app/digest.py` | Scheduled 3x daily WhatsApp updates: ONE message per slot covering every profile. |
| `psx_app/health.py` | Data-problem registry and the alert list shown in the alert box. |
| `psx_app/history.py` | Price history from PSX's official daily "Market Summary (Closing)" downloads. |
| `psx_app/horizon.py` | Horizon engine: gives every stock ONE primary holding horizon and the exit plan that goes with it. |
| `psx_app/indicators.py` | Deterministic technical indicators and Trend + Momentum strategy engine (pure Python, no external ML/TA deps). |
| `psx_app/instance.py` | Single-instance guard: only one copy of the app may run on a data folder (two would double-trade and double-message). |
| `psx_app/investing.py` | Investing.com access: technical verdicts, news, and PSX-symbol -> page mapping. |
| `psx_app/investing_engine.py` | Hand-run controls for the Investing.com engine choice (built-in or Scrapling): status, a test request and a bulk update. |
| `psx_app/investing_scrapling.py` | Optional second engine for reading Investing.com pages, built on Scrapling (https://github.com/D4Vinci/Scrapling). |
| `psx_app/ledger.py` | Per-profile money ledger: every movement of cash in or out, with a running balance. |
| `psx_app/market.py` | PSX trading-hours helper (PKT). Windows and holidays come from settings. |
| `psx_app/mobile.py` | JSON API for a mobile app (/api/m/v1/...), secured with revocable bearer tokens. |
| `psx_app/nccpl.py` | NCCPL market information (https://www.nccpl.com.pk/market-information). One page holds every table; this module saves the ones the app can use, once per trading day, and reads them back. Read-only data for the Score Lab and... |
| `psx_app/performance.py` | Daily, weekly and monthly performance of one profile, rebuilt from its own trades and cash ledger. |
| `psx_app/pipeline.py` | The unified automated pipeline: Scanner -> Asad backtest validation -> Auto-trader with horizon exits. |
| `psx_app/pricealerts.py` | Price alerts for the phone: tell me when a stock rises or falls to a price, or moves by a percentage. |
| `psx_app/priceorders.py` | Price orders for manual trading: "buy or sell this stock when the price reaches X". |
| `psx_app/psx_source.py` | Official PSX data portal access: index constituents, EOD history, quotes. |
| `psx_app/push.py` | Phone push notifications through Firebase Cloud Messaging (FCM, HTTP v1). |
| `psx_app/ranges.py` | Day range and 52-week range for a stock, and a guide that turns them into sensible max-profit / max-loss settings. |
| `psx_app/risk.py` | Risk tier of each holding (high / mid / low / not rated), with the reason in plain words. |
| `psx_app/scanner.py` | Auto-buy scanner: looks at every discovered company, ranks the ones with the best technical set-up and buys within a spending limit the user sets. The normal autopilot cycle then manages those positions (guardrails and STRONG... |
| `psx_app/scheduler.py` | One 60-second tick drives everything; due-times live in SQLite so restarts lose nothing. |
| `psx_app/signals.py` | Signal selection: configurable between Auto (Investing.com if available, else PSX algorithm), PSX Algorithm only, or strict Investing.com-only for buys. |
| `psx_app/stockview.py` | One page about one stock: price, performance, technical and fundamental facts. |
| `psx_app/symbol_catalog.py` | Catalog of PSX symbol -> Investing.com page. The two sites use different codes for many companies (DINT is DNTX there), so what is known is written down, survives a database reset, and can be exported, edited and imported. |
| `psx_app/ticket.py` | Guided trade ticket for a manual buy: smart levels, 1%-rule position sizing, and pre-trade coaching. |
| `psx_app/tiers.py` | Tiered Auto-buy: one budget split into a Low Risk, a Medium Risk and a High Risk pool, each with its own rules. |
| `psx_app/timeline.py` | Timeline of everything that happened in a profile: what the user did, what the autopilot decided, what the system did. Built from the events table (with per-event detail lines) and the trades table. Trades made during an... |
| `psx_app/topstocks.py` | Top-10 lists for the Stock Detail page. |
| `psx_app/trading.py` | Mock trading engine: profiles, orders (with fees + circuit limits), realized/unrealized P&L. |
| `psx_app/universe.py` | Dynamic company discovery: index membership, history, volatility, tiers, Shariah tags, live quotes. |
| `psx_app/uploads.py` | Media uploaded from a phone, kept in the Uploads folder, one sub-folder per mobile ID. |
| `psx_app/urlcheck.py` | Server-side test of each configured URL (uses the same clients and parsers as the real app). |
| `psx_app/urls.py` | Every external URL the app uses, in one place. Defaults can be overridden from the URL Manager page. |
| `psx_app/util.py` | Money helpers. All money is stored as integer paisa (1 PKR = 100 paisa). |
| `psx_app/waha.py` | WhatsApp notifications through a self-hosted WAHA server (POST /api/sendText). |
| `psx_app/watchalerts.py` | Watchlist alerts: tell me when a stock I bookmarked ("Watch" on Trade > Opportunities) becomes worth a look. |
| `psx_app/web.py` | Flask app: login, CSRF-protected JSON API, single-page dashboard. |
| `psx_app/xmlstore.py` | XML persistence for price history, Investing.com signal snapshots, news and caches. |

## 5. Conventions every change must respect

* **Database access**: `db.row(sql, args)` returns one dict, `db.rows(sql, args)` a list of dicts, `with db.tx() as c:` for writes. `db.get_kv / set_kv` store JSON; `db.get_setting(key)` reads a user setting (`kv` key `setting:<name>`, default from `config.DEFAULT_SETTINGS`).
* **Events**: `db.log_event(profile_id, kind, message, detail=None)`; profile `0` is the system. Events feed the Timeline and, for some kinds, the mobile notification feed and push.
* **API errors**: the `@api` decorator in `web.py` maps `trading.OrderError`, `waha.WahaError`, `ValueError`, `KeyError` to HTTP 400 `{"error": ...}`; anything else is HTTP 500.
* **Auth**: dashboard routes need a login session (password hash in `kv` key `password_hash`; the first password can only be set from a private address; wrong attempts are rate-limited per IP). Every `POST` under `/api/` must send the header `X-CSRF` equal to the session token. `/api/m/...` routes use bearer tokens instead (section 14).
* **Python compatibility**: avoid syntax newer than 3.9 in application code.
* **Report staleness**: Score Lab reports carry a `rules` stamp (`dayscore.RULES`); `get_report()` hides a report made under other rules and the scheduler re-runs it.
* **Never touch production**: the deployed copy is restarted by the owner; development happens in a working copy and tests use a temporary data folder (`tests/test_core.py` `Base.setUp`).

## 6. Database

SQLite file `psx_autopilot.db`; schema in `db.py` (`SCHEMA`). All money columns end in `_p` and hold integer paisa.

### `kv`
Key-value store for JSON values: settings overrides, saved reports, queues, per-profile configs and cursors (key list below).

| Column | Definition |
|---|---|
| `key` | TEXT PRIMARY KEY |
| `value` | TEXT |

### `companies`
The discovered PSX universe: one row per listed stock with latest quote (paisa), index flags, volatility, risk tier and Shariah tag.

| Column | Definition |
|---|---|
| `symbol` | TEXT PRIMARY KEY |
| `name` | TEXT |
| `sector` | TEXT |
| `in_kse100` | INTEGER DEFAULT 0 |
| `in_kse30` | INTEGER DEFAULT 0 |
| `in_kmi30` | INTEGER DEFAULT 0 |
| `in_kmiall` | INTEGER DEFAULT 0 |
| `in_psxdiv20` | INTEGER DEFAULT 0 |
| `price_p` | INTEGER |
| `change_pct` | REAL |
| `volume` | INTEGER |
| `volatility` | REAL |
| `tier` | TEXT |
| `shariah` | TEXT |
| `bars` | INTEGER DEFAULT 0 |
| `updated` | TEXT |
| `quote_updated` | TEXT |

### `profiles`
Simulated accounts: cash, autopilot flags, max profit / loss / allocation guardrails, epoch (incremented by a reset).

| Column | Definition |
|---|---|
| `id` | INTEGER PRIMARY KEY AUTOINCREMENT |
| `name` | TEXT UNIQUE NOT NULL |
| `start_cash_p` | INTEGER NOT NULL |
| `cash_p` | INTEGER NOT NULL |
| `epoch` | INTEGER DEFAULT 1 |
| `shariah_only` | INTEGER DEFAULT 0 |
| `paused` | INTEGER DEFAULT 0 |
| `autopilot_on` | INTEGER DEFAULT 0 |
| `interval_min` | INTEGER DEFAULT 60 |
| `max_profit_pct` | REAL DEFAULT 20 |
| `max_loss_pct` | REAL DEFAULT 10 |
| `max_alloc_pct` | REAL DEFAULT 20 |
| `market_hours_only` | INTEGER DEFAULT 1 |
| `whatsapp_on` | INTEGER DEFAULT 0 |
| `manage_manual` | INTEGER DEFAULT 0 |
| `keep_if_strong` | INTEGER DEFAULT 0 |
| `trail_pct` | REAL DEFAULT 3 |
| `created` | TEXT |
| `last_run` | TEXT |
| `next_run` | TEXT |
| `last_review` | TEXT |
| `last_wa` | TEXT |

### `holdings`
Open positions per profile with the saved exit plan (stop, target, horizon, trailing %, peak).

| Column | Definition |
|---|---|
| `profile_id` | INTEGER NOT NULL |
| `symbol` | TEXT NOT NULL |
| `shares` | INTEGER NOT NULL |
| `cost_p` | INTEGER NOT NULL |
| `manual_lock` | INTEGER DEFAULT 0 |
| `opened` | TEXT |
| `fee_p` | INTEGER |
| `stop_p` | INTEGER |
| `target_p` | INTEGER |
| `stop_hit` | INTEGER DEFAULT 0 |
| `target_hit` | INTEGER DEFAULT 0 |
| `horizon` | TEXT |
| `trail_pct` | REAL |
| `peak_p` | INTEGER |
| `archetype` | TEXT DEFAULT '' |
| `regime` | TEXT DEFAULT '' |
| `be_locked` | INTEGER DEFAULT 0 |
| (table) | `PRIMARY KEY(profile_id, symbol)` |

### `trades`
Every simulated BUY / SELL with itemised charges (charges_json), source (MANUAL, AUTOPILOT, ASAD, GUARDRAIL ...), reason and realised P/L.

| Column | Definition |
|---|---|
| `id` | INTEGER PRIMARY KEY AUTOINCREMENT |
| `profile_id` | INTEGER NOT NULL |
| `epoch` | INTEGER NOT NULL |
| `ts` | TEXT NOT NULL |
| `symbol` | TEXT NOT NULL |
| `side` | TEXT NOT NULL |
| `shares` | INTEGER NOT NULL |
| `price_p` | INTEGER NOT NULL |
| `fee_p` | INTEGER NOT NULL |
| `source` | TEXT NOT NULL |
| `reason` | TEXT |
| `realized_p` | INTEGER DEFAULT 0 |
| `charges_json` | TEXT |
| `buy_fee_p` | INTEGER |
| `buy_fee_est` | INTEGER DEFAULT 0 |
| `archetype` | TEXT DEFAULT '' |
| `regime` | TEXT DEFAULT '' |
| `hold_days` | INTEGER DEFAULT 0 |
| `entry_ts` | TEXT DEFAULT '' |
| `horizon` | TEXT DEFAULT '' |
| `exit_kind` | TEXT DEFAULT '' |

### `watchlist`
Stocks a profile bookmarked with Watch (also read by watch alerts, the autopilot watchlist entries and the Investing.com refresh).

| Column | Definition |
|---|---|
| `profile_id` | INTEGER NOT NULL |
| `symbol` | TEXT NOT NULL |
| (table) | `PRIMARY KEY(profile_id, symbol)` |

### `cooldowns`
Per profile and symbol: no automated re-buy before this date.

| Column | Definition |
|---|---|
| `profile_id` | INTEGER NOT NULL |
| `symbol` | TEXT NOT NULL |
| `until` | TEXT NOT NULL |
| (table) | `PRIMARY KEY(profile_id, symbol)` |

### `signals`
Latest verdict per symbol and source (investing, computed, demo).

| Column | Definition |
|---|---|
| `symbol` | TEXT NOT NULL |
| `source` | TEXT NOT NULL |
| `ts` | TEXT NOT NULL |
| `verdict` | TEXT |
| `rsi` | REAL |
| `macd` | REAL |
| `ma_buy` | INTEGER |
| `ma_sell` | INTEGER |
| `ind_buy` | INTEGER |
| `ind_sell` | INTEGER |
| `reliable` | INTEGER DEFAULT 1 |
| (table) | `PRIMARY KEY(symbol, source)` |

### `nccpl_var`
NCCPL VaR margin and haircut per stock per day.

| Column | Definition |
|---|---|
| `date` | TEXT NOT NULL |
| `symbol` | TEXT NOT NULL |
| `var_value` | REAL |
| `haircut` | REAL |
| `avg26` | REAL |
| `acc_qty` | REAL |
| `half_hour` | REAL |
| `free_float` | REAL |
| (table) | `PRIMARY KEY(date, symbol)` |

### `nccpl_flows`
NCCPL FIPI / LIPI flows by client type and sector per day and market (REG is the only market used for sector flow).

| Column | Definition |
|---|---|
| `date` | TEXT NOT NULL |
| `kind` | TEXT NOT NULL |
| `client` | TEXT NOT NULL |
| `sec_code` | TEXT NOT NULL DEFAULT '' |
| `sector` | TEXT DEFAULT '' |
| `market` | TEXT NOT NULL DEFAULT '' |
| `buy_vol` | REAL |
| `buy_val` | REAL |
| `sell_vol` | REAL |
| `sell_val` | REAL |
| `net_vol` | REAL |
| `net_val` | REAL |
| `usd` | REAL |
| `date_guess` | INTEGER DEFAULT 0 |
| `client_group` | TEXT DEFAULT '' |
| `implied_buy_px` | REAL |
| `implied_sell_px` | REAL |
| (table) | `PRIMARY KEY(date, kind, client, sec_code, market)` |

### `nccpl_settle`
Share of each stock's trading that settled in investors' own accounts (UIN).

| Column | Definition |
|---|---|
| `date` | TEXT NOT NULL |
| `symbol` | TEXT NOT NULL |
| `name` | TEXT DEFAULT '' |
| `trade_vol` | REAL |
| `trade_val` | REAL |
| `uin_vol` | REAL |
| `uin_val` | REAL |
| `pct_vol` | REAL |
| `pct_val` | REAL |
| (table) | `PRIMARY KEY(date, symbol)` |

### `nccpl_mfs`
Margin financing (MFS) position per stock per day.

| Column | Definition |
|---|---|
| `date` | TEXT NOT NULL |
| `symbol` | TEXT NOT NULL |
| `name` | TEXT DEFAULT '' |
| `open_vol` | REAL |
| `open_val` | REAL |
| `release_vol` | REAL |
| `release_val` | REAL |
| `takeup_vol` | REAL |
| `takeup_val` | REAL |
| `markup` | REAL |
| `net_vol` | REAL |
| `net_val` | REAL |
| `net_pct` | REAL |
| `free_float` | REAL |
| `pct_financed` | REAL |
| (table) | `PRIMARY KEY(date, symbol)` |

### `symbol_map`
PSX symbol to Investing.com page slug (verified / manual flags).

| Column | Definition |
|---|---|
| `symbol` | TEXT PRIMARY KEY |
| `slug` | TEXT NOT NULL |
| `verified` | INTEGER DEFAULT 0 |
| `manual` | INTEGER DEFAULT 0 |
| `updated` | TEXT |

### `events`
Timeline and notification feed: kind user | autopilot | scan | alert | priceorder | pricealert | watchalert | notice | system | whatsapp | profile.

| Column | Definition |
|---|---|
| `id` | INTEGER PRIMARY KEY AUTOINCREMENT |
| `ts` | TEXT |
| `profile_id` | INTEGER |
| `kind` | TEXT |
| `message` | TEXT |
| `detail` | TEXT |

### `ledger`
Per-profile cash ledger with running balance (FUNDING, DEPOSIT, WITHDRAWAL, BUY, BUY_FEE, SELL, SELL_FEE, RESET).

| Column | Definition |
|---|---|
| `id` | INTEGER PRIMARY KEY AUTOINCREMENT |
| `ts` | TEXT |
| `profile_id` | INTEGER |
| `epoch` | INTEGER DEFAULT 0 |
| `kind` | TEXT |
| `symbol` | TEXT |
| `trade_id` | INTEGER |
| `description` | TEXT |
| `amount_p` | INTEGER |
| `balance_p` | INTEGER |

### `api_tokens`
Hashed bearer tokens for the mobile API (scope read / trade / trade_manual / trade_agent).

| Column | Definition |
|---|---|
| `id` | INTEGER PRIMARY KEY AUTOINCREMENT |
| `name` | TEXT |
| `token_hash` | TEXT UNIQUE |
| `prefix` | TEXT |
| `created` | TEXT |
| `last_used` | TEXT |
| `revoked` | INTEGER DEFAULT 0 |
| `scope` | TEXT DEFAULT 'read' |

### `push_devices`
Firebase Cloud Messaging registrations of phones.

| Column | Definition |
|---|---|
| `id` | INTEGER PRIMARY KEY AUTOINCREMENT |
| `token_id` | INTEGER |
| `fcm_token` | TEXT UNIQUE NOT NULL |
| `profiles` | TEXT |
| `platform` | TEXT DEFAULT 'android' |
| `name` | TEXT DEFAULT '' |
| `created` | TEXT |
| `last_seen` | TEXT |
| `last_ok` | TEXT |
| `last_error` | TEXT |
| `fails` | INTEGER DEFAULT 0 |

### `price_orders`
Manual day orders: buy or sell when the price reaches X.

| Column | Definition |
|---|---|
| `id` | INTEGER PRIMARY KEY AUTOINCREMENT |
| `profile_id` | INTEGER NOT NULL |
| `symbol` | TEXT NOT NULL |
| `side` | TEXT NOT NULL |
| `shares` | INTEGER NOT NULL |
| `price_p` | INTEGER NOT NULL |
| `direction` | TEXT NOT NULL |
| `price_at_create_p` | INTEGER |
| `status` | TEXT NOT NULL DEFAULT 'pending' |
| `created` | TEXT |
| `expires` | TEXT |
| `note` | TEXT |
| `trade_id` | INTEGER |
| `filled_at` | TEXT |
| `source` | TEXT |
| `reason` | TEXT |
| `client_id` | TEXT |
| `epoch` | INTEGER DEFAULT 1 |

### `price_alerts`
Phone price alerts (above, below, rise_pct, fall_pct).

| Column | Definition |
|---|---|
| `id` | INTEGER PRIMARY KEY AUTOINCREMENT |
| `token_id` | INTEGER |
| `client_id` | TEXT |
| `profile_id` | INTEGER DEFAULT 0 |
| `symbol` | TEXT NOT NULL |
| `kind` | TEXT NOT NULL |
| `target_p` | INTEGER |
| `pct` | REAL |
| `ref_p` | INTEGER |
| `repeat` | INTEGER DEFAULT 0 |
| `armed` | INTEGER DEFAULT 1 |
| `status` | TEXT NOT NULL DEFAULT 'active' |
| `note` | TEXT |
| `created` | TEXT |
| `fires` | INTEGER DEFAULT 0 |
| `last_fired` | TEXT |
| `last_price_p` | INTEGER |

### `mobile_devices`
Mobile ID to token binding for uploads.

| Column | Definition |
|---|---|
| `mobile_id` | TEXT PRIMARY KEY |
| `token_id` | INTEGER UNIQUE |
| `created` | TEXT |
| `last_upload` | TEXT |

### `mobile_files`
Metadata of files uploaded from a phone.

| Column | Definition |
|---|---|
| `id` | INTEGER PRIMARY KEY AUTOINCREMENT |
| `mobile_id` | TEXT NOT NULL |
| `name` | TEXT NOT NULL |
| `original` | TEXT |
| `size` | INTEGER |
| `mime` | TEXT |
| `sha256` | TEXT |
| `note` | TEXT |
| `uploaded` | TEXT |
| `deleted` | INTEGER DEFAULT 0 |

### `api_orders`
Idempotency record of orders placed through the mobile API (token + client_id).

| Column | Definition |
|---|---|
| `token_id` | INTEGER NOT NULL |
| `client_id` | TEXT NOT NULL |
| `profile_id` | INTEGER |
| `payload` | TEXT |
| `response` | TEXT |
| `ts` | TEXT |
| (table) | `PRIMARY KEY(token_id, client_id)` |


### `kv` keys in use

| Key | Content |
|---|---|
| `password_hash`, `flask_secret` | login hash; session signing secret |
| `setting:<name>` | user overrides of `config.DEFAULT_SETTINGS` (fees, volatility thresholds, WAHA, NCCPL, market windows, holidays ...) |
| `scan:<pid>`, `scan_last:<pid>`, `scan_state:<pid>` | Auto-buy config, last scan result (the scan table), running state |
| `asad:<pid>`, `asad_last:<pid>` | Asad config and last run |
| `agentwatch:<pid>`, `agentwatch_state:<pid>`, `agentwatch_res:<pid>` | agent-watch config, state and opinions |
| `dayscore_report`, `dayscore_error`, `dayscore_rerun` | saved Score Lab report, last failure, the rules stamp already re-run |
| `research_queue`, `research_rows` | **"+ Research" queue** (list of symbols) and the Score Lab result row of each queued stock |
| `watch_alert_state` | last verdict / entry-zone state per `profileId:SYMBOL` for watchlist alerts |
| `last_universe_at`, `last_quotes_at`, `last_macro_at`, `universe_status`, `kmiall_loaded`, `macro:<label>` | discovery and quote bookkeeping, index strip cache |
| `investing_blocked_until`, `investing_block_reason`, `investing_last_ok`, `investing_engine_last`, `map_miss:*`, `map_rejected:*` | Investing.com back-off and mapping memory |
| `nccpl_*` (`nccpl_last`, `nccpl_last_ok`, `nccpl_daily`, `nccpl_inbox_seen`, `nccpl_blocked_until`, `nccpl_block_reason`) | NCCPL fetch / inbox bookkeeping |
| `nccpl_scan` | folder-scan bookkeeping: `last` (when, why, files read / failed / waiting) and `retry_at`; the scan slots already done today are kept here too |
| `push_cursor`, `push_last` | last event id pushed, last push report |
| `digest_*`, `health:*`, `fund_try:*`, `urlcheck:*`, `stk:*`, `backfill_last_at` | day summary, data-health streaks, fundamentals retry, URL tests, stock-view cache, history backfill |

## 7. Runtime: scheduler tick and process model

`psx_cli.py serve` builds the Flask app (`web.create_app`), starts `scheduler.start()` and serves. `scheduler.tick()` runs every 60 seconds (and once at start-up) under a lock, so a slow pass never overlaps itself. In order:

1. **Discovery** in a background thread when the last refresh is older than 20 hours (or the table is empty): `universe.refresh_universe()`.
2. **Quotes**: `universe.ensure_quotes()` while the market is open (or once at start-up).
3. **Index strip**: `universe.refresh_macro()` every 10 minutes while open, hourly when closed.
4. `priceorders.run_checks()`, `pricealerts.run_checks()`, **`watchalerts.check()`**, `ticket.run_checks()` (stop / target checks).
5. `history.maybe_daily()` (history backfill), **`dayscore.refresh_stale()`**, `horizon.warm_fundamentals()` (reads a few PSX company pages per pass).
6. `nccpl.maybe_scan()` (the NCCPL folder scan: at start-up, then Mon-Fri 19:30 and 20:30 PKT), `push.dispatch()`, `nccpl.maybe_daily()`.
7. For each profile that is due (`autopilot.due_profiles()`): `autopilot.run_cycle(pid)` **in its own thread**.
8. `agents.watch.review_due()`, `digest.maybe_send()`, `autopilot.due_reviews()` (long-term WhatsApp reviews).

Long jobs (discovery, Score Lab runs, the research queue, scans, Asad runs, history backfill) run in daemon threads with their own status objects so requests return immediately; the page polls the status endpoints.

## 8. Data sources, scrapers and parsers

### 8.1 PSX Data Portal (`psx_source.py`, `universe.py`, `history.py`, `horizon.py`)

Base `https://dps.psx.com.pk` (undocumented endpoints; every parser is defensive and `psx_cli.py selftest` shows what the live site returned).

* **Universe and flags**: index constituent pages for `KSE100`, `KSE30`, `KMI30`, `PSXDIV20` and the KMI All Share list (`config.CORE_INDICES`, `KMI_ALL_CANDIDATES`); `universe._fetch_flags()` -> `companies` rows with `in_kse100`, `in_kse30`, `in_kmi30`, `in_kmiall`, `in_psxdiv20`, sector, price. `classify.shariah_for`: KMI-30 or KMI-All member = Islamic; otherwise Conventional only when the full KMI list was loaded, else Unverified.
* **Quotes**: market watch (`fetch_market_watch`), refreshed while the market is open (`quote_refresh_sec`, default 300).
* **History**: `history.sync()` downloads PSX's daily *Market Summary (Closing)* ZIP per trading day (all symbols), writes `data/history/<SYMBOL>.xml`, and compares PSX's own LDCP with the stored previous close to detect bonus / split / dividend adjustments, rescaling earlier bars so indicators see no fake crash. `history.maybe_daily()` backfills the full EOD series per stock from the portal's per-stock `timeseries/eod/<SYMBOL>` endpoint for stocks with under 200 stored days (up to `backfill_bars` = 400). Today's live price is kept as a *provisional* bar until the official file arrives (provisional bars are excluded from back-tests).
* **Index cards** (KSE-100, KSE-30, KMI-30, KSE All Share, KMI All Shares, PSX Div 20): `psx_source.parse_index_panels()` reads the portal home page panels (`data-name="KSE100"`, ..., `PSXDIV20`; mapping in `config.PORTAL_INDEX`); Investing.com index pages are the fallback (`config.MACRO_INDICES`).
* **Fundamentals**: the company page gives dividend yield and P/E (`horizon.fundamentals`, `warm_fundamentals`), kept 7 days, retried after 6 hours on failure.

### 8.2 Investing.com (`investing.py`, `investing_engine.py`, `investing_scrapling.py`, `symbol_catalog.py`)

* `technical_for(symbol)` fetches the equity's technical page, `parse_technical()` extracts the **summary verdict** (STRONG BUY / BUY / NEUTRAL / SELL / STRONG SELL), RSI, MACD and moving-average / indicator buy-sell counts; `store_investing()` saves them to `signals` (source `investing`) and an XML snapshot.
* Symbol mapping: PSX symbol -> Investing.com slug via `symbol_map`, `symbol_catalog.json` (curated + learned), name matching (`auto_map_all`, `suggestions`) and manual entry on the Data Sources page.
* Politeness: 3 to 6 second pauses (`investing_delay_min/max`), caching (`signal_ttl_min` = 50 min), and automatic back-off after HTTP 403/429 or a challenge page (`investing_blocked_until`). It never tries to defeat a challenge.
* **Signal selection** (`signals.py`, setting `signal_source`): `auto` = Investing.com when available and not blocked, else the app's own algorithm; `psx` = own algorithm only; `investing` = strict, only Investing.com may trigger a buy. `signals.best(symbol)` returns the display verdict (an Investing verdict younger than 24 h wins, else the stored `computed` one). `signals.may_trigger_buy(sig)` requires a reliable signal of an allowed source no older than `buy_signal_max_age_min` (180).

### 8.3 Own technical verdict (`indicators.py`)

`compute_signal(bars)` needs at least 35 bars. It counts 12 moving averages (SMA and EMA of 5, 10, 20, 50, 100, 200 against the price) and up to 10 oscillators (RSI, MACD, StochRSI, ROC and, with high/low, Stochastic, ADX, Williams %R, CCI, Ultimate Oscillator, Bull/Bear Power; ATR is reported, not counted). `verdict_from_counts(buy, sell, neutral)`: with `s = (buy - sell) / total`, `s >= 0.7` STRONG BUY, `>= 0.25` BUY, `<= -0.7` STRONG SELL, `<= -0.25` SELL, else NEUTRAL.

### 8.4 NCCPL (`nccpl.py`)

Source: `https://www.nccpl.com.pk/market-information`. Saved once per trading day: VaR margins / haircuts (`nccpl_var`), FIPI and LIPI flows by client type, by sector and as a summary (`nccpl_flows`), margin financing (`nccpl_mfs`), UIN settlement share (`nccpl_settle`).

* **XML inbox** (preferred, because NCCPL often refuses programs): the owner's own scheduler drops the day's FIPI/LIPI XML into `nccpl_inbox_dir` (default `data/nccpl_inbox`). Only names matching `NCCPL_FIPI_LIPI_YYYYMMDD*.xml` (`nccpl.FILE_RE`, case-insensitive, a real calendar-shaped date) are picked up. **Schedule** (`nccpl.maybe_scan`, called from the 60-second tick): one scan **at start-up**, then **Monday to Friday at the times in setting `nccpl_scan_times`** (default `19:30,20:30` PKT; `set_scan_times` validates `HH:MM`), each slot once a day (slots that were missed collapse into a single scan), and the **Scan Folder Now** button (`POST /api/nccpl/inbox/run` -> `scan_now('manual')`). A scan reads **every new or changed matching file, oldest first** (at most the newest `MAX_BACKLOG` = 10), skips a file still being written (it is counted as `waiting` and retried on the next minute), and records the outcome in kv `nccpl_scan`. A file is read again only when its name / time / size signature changes. The trade date comes **from inside the XML** (the file `..._20261205.xml` may hold 2026-12-04), never from the file name or the clock. `save()` replaces the trade date's rows first (var by date; flows by date + kind; mfs and settle by date), so a re-uploaded file never duplicates a day.
* **Download** (optional): Scrapling (http or browser mode) or the built-in client, 2 to 4 seconds between requests; a 403/429/503 or a challenge pauses all NCCPL requests for 30 minutes (`nccpl_blocked_until`).
* **Market filter**: only **`REG`** (regular market) rows are stored for `fipi_sector` / `lipi_sector` (`parse_flows` drops BNB, FUT, NDM, GEM and total rows there) and only **`REG`** rows feed the sector-flow numbers used in scoring and horizons. `FUT` (futures), `NDM` / `GEM` (odd-lot / deliverable-future markets) and **`BNB`** (bonds; sector S0036, `nccpl.DEBT_SECTOR`) are not regular stock buying and selling, so the sector-flow query filters `market='REG'` (`nccpl.EQUITY_MARKETS` = REG, NDM, GEM are only the cash-market codes accepted when a day is summarised).
* **Flow definition** (`nccpl.sector_flows`, `horizon.flows`): per sector, the net rupees (`net_val`) of institutions (mutual funds, foreign corporates, banks / DFIs, insurance) versus retail, over the last 5 saved days for the blended score (`flows(days)` with up to 15 days for the horizon accumulation test; at least `MIN_FLOW_DAYS` = 5 saved days are needed for a 15-day statement).

## 9. Scoring formulas

There are **four different scores**. Do not mix them up.

### 9.1 Auto-buy score (`scanner.score`)

`score = 30 * ma_buy/(ma_buy+ma_sell)` (15 if no counts)
`+ RSI part` (20 for RSI 45-65; `20*(rsi-25)/20` below 45; `20*(75-rsi)/10` from 65 to 75; 0 above 75; 10 when unknown)
`+ 10` if MACD > 0
`+ 20 * min(mom20, 15) / 15` (20-day momentum, only when positive)
`+ 20 * min(volatility, 3.5) / 3.5`
`- 10` when the stock is already up 5% or more today. Result clamped at 0, rounded to 0.1, maximum 100. Without the volatility part the maximum is 80 (`topstocks.TECH_MAX`).

Auto-buy settings compare it with **Minimum score** (default 55) and **Max Score cap** (default 85; 0 = off; cap must not be below the minimum).

### 9.2 Blended score (`topstocks.py`, shown on Opportunities and the Top 10 "Best set-ups")

`score = 0.65 * technicals + 0.20 * liquidity + 0.15 * flow` (each part 0-100).

* **technicals** = `scanner.score(..., volatility=None) / 80 * 100`.
* **liquidity** = half *turnover points* + half *relative-volume points* (relative volume only when known): turnover points = `clamp(log10(turnover / 5M) / log10(200M / 5M) * 100)` (0 at PKR 5M, 100 at PKR 200M); rvol points = `clamp((rvol - 0.5) / 1.5 * 100)` (0 at 0.5x, 100 at 2x); `turnover = price * volume`, `rvol = volume / 20-day average volume`.
* **flow** = `50 + 50 * institutional_net_5d_of_sector / largest_abs_sector_move` (50 = neutral or no NCCPL data), from `REG` market flows.

Stocks below PKR 5M turnover go to the *Speculative* list instead of *Best set-ups*; a SELL verdict removes a stock from *Best set-ups*. The row's `reason` is the first matching trigger: Breakout + High Vol, Oversold Bounce, Pullback in Uptrend, Quiet Accumulation, 20MA Breakout (+ Vol), MACD Cross, then Uptrend Intact / Momentum Build / Early Set-up.

### 9.3 Score Lab score (`dayscore.py`)

0-100 daily short-term score: signal 25 (STRONG BUY 25, BUY 15, anything else cannot be bought), moving-average agreement 15, indicator agreement 10, RSI 10, MACD and trend strength 10, 20-day momentum 10, volume 10, closeness to support 10 (`dayscore.WEIGHTS`). Used only by the Score Lab, the *Extended* warning, Best-zone logic and the Auto-buy Score Lab guardrails.

### 9.4 Risk tiers

* **Stock tier** (`classify.tier_for`, stored in `companies.tier`): 90-day daily volatility `>= high_vol` (2.5%) = HIGH; `< low_vol` (1.5%) and member of KSE-30 or PSX Div 20 = SAFE; otherwise MEDIUM; no volatility yet = UNRATED.
* **Screener tier** (`risk.screen_tier`): turnover under PKR 10M, or 20-day volatility `>= high_vol` = High Risk; turnover over PKR 50M and volatility `< low_vol` = Low Risk; else Medium. `risk.SCREEN_FLOOR` = PKR 5M.

## 10. Investment horizons and exit rules (`horizon.py`)

Each stock gets one **primary horizon** (`classify`): the first fit in the order Long, Medium, Short; the others are listed as `also`. With no trigger it shows the Short-Term plan as "(early)".

| Horizon | Span | Target | Stop | Buy trigger (`_short`, `_medium`, `_long`) |
|---|---|---|---|---|
| Short-Term | 2-10 days (swing) | +6% | 2.5%, sized as 1.5 x the 20-day average range kept within 2.5%-4% (a profile may fix its own) | any of: Breakout + High Vol (up on 2x usual volume), RSI bounce (RSI < 40 and turning up), Pullback in Uptrend (down today with most MAs still Buy), MACD cross above signal |
| Medium-Term | 2-8 weeks | +15% | 5% **trailing** | price above its 50-day average AND RSI 50-70 AND (institutional inflow into the sector over the last 1-5 saved days OR 20-day gain over 5%) |
| Long-Term | 3+ months | +25% | 8% **trailing** | (KSE-30 member OR dividend yield >= 6% OR P/E <= 10) AND price above its 200-day average (50-day while fewer than 200 days are stored) |

* `plan(horizon, entry, atr, cfg)` returns `{entry, target, target_pct, stop, stop_pct, trail_pct, reward_risk, text}`; a profile can override numbers with `hz_<horizon>_target / _stop / _trail` in its Auto-buy config.
* **Verdict alignment** (`horizon.align(c, verdict)`): a horizon badge is *active* only while the verdict is BUY or STRONG BUY. Otherwise the label becomes gray **Watchlist (Value | Trend | Swing)** (or plain "Watchlist" for a partial fit) with the note "Wait for a BUY or STRONG BUY verdict", while keeping the plan and levels. `slim()` is the row version; `classify_all(cfg)` caches all stocks for 5 minutes.
* **Exits of held positions** (`pipeline.exits`, `horizon.exit_status`, `effective_stop`, `track_peaks`): `exits` sells when the price is at or under the stop (for a trailing plan the larger of the saved stop and `peak x (1 - trail%)`, with peaks kept in `holdings.peak_p` and only raised on quotes under 20 minutes old) or at or over the target; stale quotes never sell, and a hand-bought position is only sold when the profile handed it over (`manage_manual`). `exit_status` also labels a position *Stop Triggered*, *Target Reached*, *Near Target* (85% of the way to the target), *Hold - Trend Intact* or *Hold - Trend Weak* (`trend_ok`: short horizon above its 20-day average, medium and long above the 50-day average); the trend label informs, it does not sell. Profile guardrails (`max_profit_pct`, `max_loss_pct`) still apply; a position with a saved plan is governed by the plan except for the max-loss guard.

## 11. Score Lab (`dayscore.py`)

Purpose: test whether the daily score, replayed on a stock's own history, would have made money after costs. Read-only: nothing here trades.

**Constants**: `MIN_BARS_TOTAL = 120` finished stored days; warm-up `warm_for(n) = max(40, min(200, n - 120))`; tested stretch up to `EVAL_DAYS = 120`; **65% tuning / 35% unseen test** (`TEST_FRAC = 0.35`); `FIT = {win_rate 55, avg_net 0.5, profit_factor 1.3, top_share 30}`; `MIN_SCORE` default 60; `BUCKETS = 40-50, 50-60, 60-70, 70-80, 80-100`; `BUCKET_MIN_TRADES = 5`; `MIN_TRAIN, MIN_TEST = 15, 6`; for 120-260 stored days (`SHORT_HISTORY_DAYS`) the minimums are `5 tuning / 2 test` (`min_trades(n)`); slippage per tier HIGH 0.30%, MEDIUM 0.15%, SAFE 0.05% (whole round trip) plus PSX charges.

**Algorithm** (`analyse(symbol, tier, min_score)`): for each day `i` in the tested stretch compute features using only data up to day `i`; `evaluate()` gives the score and eligibility (verdict must be STRONG BUY / BUY; not already up 5% on the signal day; volume floor per tier). If eligible `simulate()` plays the trade: buy the **next open** (close if no open stored; skipped when the open gaps more than 2% above the signal close), stop at 1x the stock's average daily range (kept 2%-4%), target 1.5x the stop, stop moved to break-even once the gain equals the stop distance, exit on a SELL / STRONG SELL verdict, always out at the close of day 3; locked lower circuit (-7.2%) delays the exit. Trades of score >= `min_score` are chained without overlap for the Fit test; *every* eligible signal (score >= 40) is also recorded in `independent` for the band statistics. A baseline "enter on any day" is simulated every 3rd day for comparison.

**Status** (`status_for`): `not enough history` (< 120 days), `not enough evidence` (too few trades on a part), `fits` (passes `passes()` on tuning AND test), `no fit` (otherwise). `thin` marks results from the 5/2 minimums.

**Zones** (`zone_of`): per-stock bands; **best** = the band with the highest profit factor among bands with **at least 5 trades** and a positive average net (a 70-80 band with 6 trades beats a 50-60 band with 3); **extended** = today's Score Lab score > 80 while the stock's own 80-100 band has trades and a negative average net; `pill` = "Extended (>80) - Best Edge: <band>".

**Auto-buy guardrails** (`gate`, `extended_reason`, `lab_row`, used by `scanner.lab_skip`): `skip_extended` (default on) defers an Extended stock with the scan-table text "Skipped: Score 82.2 Extended - wait for 70-80 pullback"; `score_lab_gate` (default off) requires a Fit or a positive average net on at least `need_test` test trades; `score_lab_value_fallback` (default on) lets a Long-Term full-fit (KSE-30 / dividend / low P/E) setup through without a Fit. `lab_row` computes a fresh row per shortlisted stock (cached 15 minutes) with the minimum score of the last saved Score Lab run.

**Drill-down payload** (`stock_detail` -> `GET /api/dayscore/stock/<symbol>`): `row`, the last 40 `trades`, `weights`, **`chart`** (`bands` with win rate / average net / trades, `best`, `extended`, `cum` = cumulative compounded return after each trade with a `test` flag, `split`, `train_total`, `test_total`) and **`summary`** (two plain-English sentences from `verdict_summary`). The page draws two SVG charts (band performance; cumulative return, tuning vs. test) and a callout, and hides the score table, the band table and the trade log behind a **More Detail / Hide Detail** button.

**Research queue** ("+ Research" on Opportunities): `research_queue()` / `research_set(symbol, on)` / `research_clear()` persist a list (max 40) in `kv research_queue`; adding a stock starts `research_start()` in a background thread that runs `analyse()` for each queued stock and stores the row (plus `summary`, `inv`, `tested_at`) in `kv research_rows`. It never touches the main report. The Score Lab page shows the queue as removable tags (`[MFL x] [EFERT x] [Clear All]`) in the filter bar plus a results table; a finished full run re-tests the queue with the new minimum score.

**Runs**: `start(params)` launches the full report in a thread (`run_report`), saved to `kv dayscore_report`; `refresh_stale()` re-runs when the saved `rules` stamp is old.

## 12. Asad: the PyBroker agent (`asad.py`, `agents/pybroker_agent.py`, `agents/watch.py`)

* `agents/pybroker_agent.py` back-tests three long-only rules on one stock's stored daily history with PyBroker (fees included; open/high/low set equal to the close, orders fill at the daily close): **trend** (10/30-day average crossover), **breakout** (new 20-day high, exit below the 10-day low) and **dip** (RSI(14) < 35, exit when RSI > 55 or after 15 days). `auto` tries all three and reports the best record. It needs 120 stored days (30 warm-up, about 50 to build the rule, the newest 40 days or 30% of a longer history unseen) and answers with a **verdict** (BUY / HOLD / SELL / WAIT) and a **track-record score** with a rating (Supportive >= 65, Mixed >= 40, Weak, Too few trades). Results are cached for 6 hours.
* **As a validator**: `pipeline.validator(cfg)` returns the agent that must agree before an Auto-buy purchase (`agents.gate(agent_id, symbol, agent_min_score)`: verdict BUY and score >= `agent_min_score`, default 50). When the engine is not installed the stock is bought without validation and the Timeline says so.
* **As an investor**: `asad.run(pid)` invests its own budget (separate positions, `trading.owners(pid)` = `asad`), `asad.check_split` keeps Auto-buy + Asad budgets within the profile's value, and buys follow the same horizon / cap pipeline.
* `agents/watch.py` ("agent watch") reviews held stocks and shows opinions; advice only, never an order.
* `backtest.py` is a separate lightweight pure-Python backtester (Trend + Momentum or Indicator Consensus) used by the CLI.

## 13. Auto-trader execution lifecycle

One **autopilot cycle** (`autopilot._run_cycle(pid)`, per profile, in its own thread; due times in `profiles.next_run`, `interval_min`):

1. **Guardrails** on every holding: `max_profit_pct` / `max_loss_pct` (positions with a saved plan are only subject to the max-loss guard); optional trailing protection (`trail_pct`, `keep_if_strong`). Sells are `GUARDRAIL` trades; with auto-sell off the cycle only alerts.
2. **Horizon exits** (`pipeline.exits`): target, stop-loss or trailing stop saved with each position.
3. **Technical exits**: STRONG SELL verdicts (manual positions are locked unless `manage_manual`).
4. **Watchlist entries**: STRONG BUY from Investing.com on watchlisted stocks.
5. **Auto-buy scan** (`scanner.scan(pid)`), described below.
6. **Asad** (`asad.run(pid)`) with his own budget.
7. Housekeeping, then one WhatsApp message (if `whatsapp_on`) and Timeline entries.

**Scanner** (`scanner._candidates` then `_scan`):

1. Pre-filters on every priced company in the allowed risk tiers (`risk`: safe / balanced / all, or **`tiered`**, the default for a profile with no saved Auto-buy settings, see 13.1): not held, not in cooldown (`cooldown_days`, `loss_cooldown_days`), Shariah-only profiles need Islamic, not near the circuit (change < 7.4 - 1%), not already bought today, reliable verdict that is not SELL / STRONG SELL, sector count under `max_per_sector`, **do-not-chase** limits (`max_rsi` 70, `max_gain_20d` 30%, `max_gain_today` 5%), **liquidity floor** `min_turnover` (20-day average turnover, default PKR 10M). Rank by the Auto-buy score; keep the top `shortlist` (12).
2. For each shortlisted stock: fresh signal; only a **fresh STRONG BUY** continues; then chase check, `min_score`, `max_score` cap, horizon classification and allowed horizons, **Score Lab guardrails** (`lab_skip`), then **Asad / chosen agent validation**. Every outcome is written to the row's `result` in `res["considered"]` (the scan table).
3. Buy the best qualified stocks within `slots` (`max_positions`, `max_buys_per_day`, `stop_after_loss_pct`), each sector at most `max_per_sector`.
4. **Sizing** per stock: `min(remaining budget / picks, equity * max_alloc_pct)` (in `tiered` mode: `min(tiers.risk_spend, equity * max_alloc_pct, the tier's pool room)`, see 13.1), cut by cash, then `pipeline.fit_spend` applies the **High Risk cap** (`max_high_risk_pct`, default 20% of the robots' budget) and **sector cap** (`max_sector_pct`, default 25%); purchases under `min_position` (PKR 20,000) are skipped.
5. `pipeline.buy` places the order through `trading.place_order` (source `AUTOPILOT` or `ASAD`) and saves the horizon plan (target, stop, trailing %, peak) with the holding.

### 13.1 Tiered Auto-buy: Low / Medium / High Risk pools (`tiers.py`)

Choose **All tiers: Low / Medium / High pools** in Settings > Auto-Trading & Horizons (`risk = "tiered"`). The robots' budget (`pipeline.cap_base`, the same base as the High Risk and sector caps) is split into three pools. Default **Cautious 60 / 30 / 10** (presets: Balanced 40 / 40 / 20, Growth 25 / 45 / 30; `tier_low_pct`, `tier_mid_pct`, `tier_high_pct` must add up to 100, `scanner.set_cfg` refuses anything else). A stock's tier is `companies.tier` (`SAFE` = Low, `MEDIUM` = Medium, `HIGH` = High); `UNRATED` stocks are never bought in this mode.

| Tier | Share | Horizons allowed (in order of preference) | Extra rules | Risk per trade |
|---|---|---|---|---|
| Low Risk | 60% | Long-Term, Medium-Term (`tiers.HORIZONS`) | the normal Auto-buy rules | 1.0% of equity (`tier_risk_low`) |
| Medium Risk | 30% | Medium-Term, Short-Term | Auto-buy score >= 72 (`tier_mid_min_score`) **and** institutions net buyers of the stock's NCCPL sector over the last 5 saved days (`hz["flow"]["inflow_5d"] > 0`); with no saved NCCPL data the stock is refused (fails closed) | 1.0% (`tier_risk_mid`) |
| High Risk | 10% | Short-Term only | fresh STRONG BUY (Auto-buy always needs it), **not flagged Extended** by the Score Lab (`tiers.lab_cfg` forces `skip_extended`), 20-day average turnover >= PKR 10,000,000 (`tier_high_min_turnover`), hard stop **2.5%** below entry (`tier_high_stop`, applied through `hz_short_stop`) | 0.5% (`tier_risk_high`) |

* **Gate** (`tiers.gate(cfg, comp, score, hz, allowed)`): returns `(reason, horizon)`; the horizon is the tier's most preferred one whose horizon card is a full fit (`hz["cards"][h]["ok"]`) and that the user allowed. A refusal reason is written to the scan row.
* **Sizing** (`tiers.risk_spend`): `shares = equity x risk% / (entry - stop)`; the spend is then cut to `max_alloc_pct` of equity, to the tier's **pool room** (`tiers.pool_room`: the pool's size minus what the robots already hold of that tier, tracked in `pipeline.exposure()["tiers"]`) and to cash. A full pool skips the tier's candidates. The High Risk cap and sector cap of `pipeline.fit_spend` still apply on top.
* Saved profiles keep the `risk` value they were saved with; only a profile with no saved Auto-buy settings starts in `tiered`.

### 13.2 Settings backup (`backup.py`)

`GET /api/settings/export/<pid>` downloads `psx-settings-<profile>-<date>.json` (format `psx-smart-advisor-settings`, version 1) holding: **risk_and_costs** (global settings such as volatility thresholds, `fee_bps`, broker minimum, sales tax, other charges, cooldowns, universe, signal source, history back-fill limits), **autopilot** (the profile's guardrails: interval, max profit / loss / allocation, trailing, market-hours flag, WhatsApp flag, manual management, Shariah-only), **auto_buy** (the whole Auto-buy configuration including horizons and the tier pools), **asad** (his configuration) and **agent_watch**. The on / off **switches** (`on`, `auto_sell`) are written for reference but are **never imported**, and no secret (WAHA key, passwords, tokens, Firebase key) is ever exported. `POST /api/settings/import/<pid>` (`{data}`) applies each section on its own (`try / except`, so one bad section does not stop the others); **risk_and_costs is all-or-nothing** (one invalid value refuses the whole section; ranges in `backup.RANGES`). The result lists what was applied and what was refused, and an event is logged. The export route returns a file, so it has its own `try / except` instead of the `@api` decorator.

**Order engine** (`trading.place_order`): validates side / shares; Shariah-only profiles; circuit (`CIRCUIT_PCT` = 7.4% blocks buys at the upper and sells at the lower limit); cash; stop below and target above the price; computes itemised charges; updates cash and holdings in one transaction; writes the `trades` row and the `ledger` entries; automated sells create cooldowns; manual trades also create a `notice` event for the phone feed. `trading.portfolio(pid)` builds the scorecard (invested, market value, unrealized / realized P/L, fees).

**Charges** (`charges.py`, PSX Schedule of Charges as of 18 Dec 2024, ready market): PSX trading fee Rs 3.50 per Rs 100,000; SECP levy Rs 0.65 per Rs 100,000; PSX regulatory fee Rs 0.62084 per Rs 100,000 until 28 Aug 2025 (discontinued from 29 Aug 2025); CVT 0%; advance tax 0%; broker commission `fee_bps` (default 15 bps = 0.15%, at least `broker_min_per_share` = Rs 0.03 a share); sales tax `sales_tax_pct` (15%) on the exchange fees and the broker commission; optional `other_charges_bps`. Each item is rounded to the paisa; capital gains tax is not modelled.

**Manual ticket** (`ticket.py`, `GET /api/ticket/<symbol>`): entry = price now; stop = 1.5 x the 20-day average daily range below it (kept 2%-7.5%) unless typed; target = 2x the stop distance above (2.0:1) unless typed; **shares = floor(equity x risk% / (entry - stop))** with risk 0.5% (Safe), 1% (Standard, default), 2% (Aggressive), cut to what cash can pay for; warnings (never refusals) for a downtrend KSE-100, a High Risk stock, a sector that would pass 30% of invested money, reward under 1.5x risk, and risking more than 2%. A horizon plan can replace the levels (`/api/horizon/<symbol>`).

## 14. Notifications, alerts and the mobile API

* **Timeline** (`timeline.py`): events + trades nested as a tree per autopilot cycle / scan.
* **WhatsApp via WAHA** (`waha.py`, `digest.py`): self-hosted WAHA (`POST {waha_url}/api/sendText`, header `X-Api-Key`, session `waha_session`). Recipients (numbers or groups) are kept in setting `waha_recipients` with an on/off switch each; `send_text` sends to every enabled recipient, in chunks of 3,500 characters, and records success or failure in `health`. Messages: autopilot updates (`build_message` / `notify`), long-term reviews, the **day-start / day-end summary** (one message for all profiles, `digest.py`, at `digest_start_time` 09:30 and `digest_end_time` 15:30 on trading days), price-order results, and **watchlist alerts** when the profile has `whatsapp_on`.
* **Firebase push** (`push.py`): FCM HTTP v1 with the service-account key `data/firebase-service-account.json`; phones register through `POST /api/m/v1/push/register`. `push.dispatch()` runs each tick, reads the notification feed since `push_cursor`, sends per phone (profile-scoped; price alerts only to the phone that made them), drops dead tokens, retries transport failures while items are younger than the age limit.
* **Notification feed** (`mobile.notifications`): events of kind `autopilot`, `scan`, `alert`, `priceorder`, `pricealert`, **`watchalert`**, `notice`.
* **Watchlist alerts** (`watchalerts.py`): for every `(profile, symbol)` in `watchlist`, `check()` compares the current verdict and entry-zone state with `kv watch_alert_state`. It fires one `watchalert` event when the verdict **rises to BUY / STRONG BUY** (rank NEUTRAL < BUY < STRONG BUY) or the stock **newly reaches its entry zone** (full-fit horizon set-up while the verdict is BUY / STRONG BUY, i.e. `horizon.cached(sym)` with `fit == "full"` and `active`). The first look at a new bookmark only records state; a fall-back resets the memory so the next rise alerts again. Delivery = Timeline + push + WhatsApp (if `whatsapp_on` and WAHA configured).
* **Price alerts** (`pricealerts.py`): phone-made alerts (`above`, `below`, `rise_pct`, `fall_pct`, optional repeat), checked on fresh quotes (< 20 minutes old), fire a `pricealert` event.
* **Price orders** (`priceorders.py`): day orders "buy or sell at price X", checked every minute against the day's circuit band.
* **Health** (`health.py`): `ok(source)` / `fail(source, message)` streaks per data source; `alerts(pid)` feeds the alert box (stale prices, failing feeds, holdings needing attention).
* **Mobile API** (`mobile.py`, base `/api/m/v1`): bearer tokens (SHA-256 hashed in `api_tokens`); scopes `read`, `trade` (may place simulated orders), `trade_manual` (only manually-owned held stocks), `trade_agent` (also new buys). Orders need a `client_id` (idempotent through `api_orders`). `GET /api/m/v1/openapi.json` describes it; `MOBILE_API.md` is the guide.

## 15. HTTP endpoints

All dashboard `/api/...` routes need the logged-in session; `POST` also needs the `X-CSRF` header. Bodies are JSON.

### 15.1 Dashboard API (`web.py`)

| Method | Path | Notes |
|---|---|---|
| GET/POST | `/login` | Password login (first run sets the password from a private address; per-IP lockout after repeated failures) |
| GET | `/favicon.ico` | Empty 204 |
| GET | `/logout` | Clears the session |
| GET | `/` | The single-page dashboard (renders index.html with the CSRF token) |
| GET | `/api/opportunities` | Every company with price, verdict, blended score, horizon (`hz`, aligned to the verdict), Score Lab zone, NCCPL smart-money block; also the index strip, discovery status and the `research` queue |
| POST | `/api/signal/refresh` | Fetch the Investing.com verdict for one symbol now |
| POST | `/api/universe/refresh` | Start market discovery in the background |
| GET | `/api/profiles` | GET: list profiles with cash and watchlist; POST: create a profile (name, budget, shariah_only) |
| POST | `/api/profiles` | GET: list profiles with cash and watchlist; POST: create a profile (name, budget, shariah_only) |
| POST | `/api/profiles/<int:pid>/update` | Change profile fields (guardrails, interval, WhatsApp flag ...) |
| POST | `/api/profiles/<int:pid>/pause` | Pause automated trading |
| POST | `/api/profiles/<int:pid>/resume` | Resume automated trading |
| POST | `/api/profiles/<int:pid>/reset` | Reset cash and holdings, start a new epoch |
| POST | `/api/profiles/<int:pid>/watch` | Add or remove a stock on the profile's Watchlist (`{symbol, on}`); watchlist alerts follow it |
| POST | `/api/orders` | Place a simulated BUY / SELL (optionally with stop, target, horizon, trailing %) |
| POST | `/api/holdings/plan` | Give an open position the exit plan of a horizon (blank = the one the engine picks): target, stop-loss and, for medium and long, a trailing stop. |
| GET | `/api/horizon/<symbol>` | The three horizon cards of a stock: set-up or watching, why, buy trigger, sell target and stop-loss. profile_id applies that profile's plan numbers. |
| GET | `/api/history/backfill` | GET: status; POST: fetch the full daily history from the PSX portal |
| POST | `/api/history/backfill` | Fetch the full daily history from the PSX data portal. Default: stocks with under 200 stored days; {"all": true} does every stock. |
| GET | `/api/pipeline/<int:pid>` | Status of Scanner -> Asad -> Auto-trader for a profile |
| GET | `/api/ticket/<symbol>` | The guided buy ticket: levels, sizing for 0.5 / 1 / 2% risk, order value, max loss and coaching warnings. Places nothing. |
| GET | `/api/priceorders/<int:pid>` | List the profile's price orders |
| GET | `/api/priceorders/range/<symbol>` | Today's price range / circuit band of a stock |
| POST | `/api/priceorders/check` | Would an order at this price fire, and cautions |
| POST | `/api/priceorders` | Create a price order |
| POST | `/api/priceorders/<int:pid>/<int:oid>/cancel` | Cancel a price order |
| GET | `/api/portfolio/<int:pid>` | Holdings, scorecard, risk mix, agent-watch light |
| GET | `/api/realized/<int:pid>` | Realised profit and charges report for a day |
| GET | `/api/performance/<int:pid>` | Daily / weekly / monthly performance series |
| GET | `/api/performance/<int:pid>/weekly` |  |
| GET | `/api/trades/<int:pid>` | Trade history |
| GET | `/api/news/<symbol>` | Saved Investing.com news for a stock |
| POST | `/api/autopilot/run` | Run one autopilot cycle now |
| POST | `/api/whatsapp/send` | Send the portfolio snapshot to WhatsApp |
| POST | `/api/whatsapp/test` | Send a test WhatsApp message |
| GET | `/api/digest` | Preview the day-start / day-end summary |
| POST | `/api/digest/send` | Send the day summary now |
| GET | `/api/scan/<int:pid>` | State and last result (scan table) of Auto-buy |
| GET | `/api/agents` | List optional agents and whether they are available |
| POST | `/api/agents/run` | Ask an agent about one stock |
| GET | `/api/agents/watch/<int:pid>` | GET: agent-watch overview; POST: set its scope |
| POST | `/api/agents/watch/<int:pid>` | GET: agent-watch overview; POST: set its scope |
| POST | `/api/agents/watch/<int:pid>/run` | Run an agent-watch review now |
| GET | `/api/asad/<int:pid>` | GET / POST Asad's config and last run |
| POST | `/api/asad/<int:pid>` | GET / POST Asad's config and last run |
| POST | `/api/asad/<int:pid>/run` | Run Asad now |
| GET | `/api/alerts` | The alert box (data problems, stale prices, holdings needing attention) |
| POST | `/api/alerts/retry` | Try the failed fetches again right now, then return the fresh alert list. |
| GET | `/api/ranges/<int:pid>` | Day / 52-week range guide for max profit / loss settings |
| GET | `/api/dayrange/<int:pid>` | Today's range of each holding |
| GET | `/api/mobile/tokens` | GET: list mobile tokens; POST: create one |
| POST | `/api/mobile/tokens` | GET: list mobile tokens; POST: create one |
| GET | `/api/mobile/catalog` | Catalog of mobile endpoints |
| GET | `/api/mobile/endpoints.<fmt>` | Endpoint list as text / markdown / json |
| GET | `/api/uploads` | Phone uploads by device |
| GET | `/api/uploads/<mobile_id>` | Files of one device |
| GET | `/api/uploads/<mobile_id>/<name>` | Download one uploaded file |
| GET | `/api/price-alerts` | All phone price alerts |
| GET | `/api/mobile/openapi.json` | OpenAPI description of the mobile API |
| POST | `/api/mobile/tokens/revoke` | Revoke a token |
| GET | `/api/ledger/<int:pid>` | Cash ledger with running balance and check |
| GET | `/api/ledger/<int:pid>/export.csv` | Ledger as CSV |
| POST | `/api/ledger/<int:pid>/deposit` | Add cash |
| POST | `/api/ledger/<int:pid>/withdraw` | Withdraw cash |
| GET | `/api/timeline/<int:pid>` | Timeline tree of events and trades |
| POST | `/api/scan/<int:pid>/config` | Save Auto-buy settings (budget, scores, caps, horizons, Score Lab guardrails, ...) |
| POST | `/api/scan/<int:pid>/run` | Start a scan-and-buy pass in the background |
| GET | `/api/learner/<int:pid>` |  |
| GET | `/api/learner/<int:pid>/tuning-log.md` |  |
| GET | `/api/whatsapp/groups` | WhatsApp groups of the WAHA account |
| POST | `/api/whatsapp/group/resolve` | Resolve a group invite link |
| POST | `/api/whatsapp/group/join` | Join a group from an invite |
| GET | `/api/whatsapp/recipients` | WhatsApp recipients |
| POST | `/api/whatsapp/recipients/add` | Add a recipient |
| POST | `/api/whatsapp/recipients/toggle` | Switch a recipient on or off |
| POST | `/api/whatsapp/recipients/remove` | Remove a recipient |
| POST | `/api/whatsapp/recipients/test` | Test one recipient |
| GET | `/api/nccpl` | NCCPL status, inbox (waiting files, scan times, next / last scan) and saved dates |
| POST | `/api/nccpl/set` | NCCPL engine, mode, inbox folder, scan times, daily switch |
| POST | `/api/nccpl/inbox/run` | Scan Folder Now: read every new or changed `NCCPL_FIPI_LIPI_YYYYMMDD*.xml` in the folder |
| GET | `/api/push` | Push status and registered phones |
| POST | `/api/push/set` | Switch push on / off |
| POST | `/api/push/test` | Send a test push |
| POST | `/api/push/remove` | Forget a phone |
| POST | `/api/nccpl/import` | Import an NCCPL XML / saved page |
| POST | `/api/nccpl/fetch` | Download the NCCPL page now |
| GET | `/api/dayscore` | Score Lab status, progress and the saved report (`?brief=1` skips the report) |
| POST | `/api/dayscore/run` | Start a full Score Lab run (`tiers`, `min_score`, `limit`, `symbols`) |
| GET | `/api/research/queue` | GET: the research queue and its results; POST `{symbol, on}` adds / removes a stock (starts a background test), `{clear: true}` empties it |
| POST | `/api/research/queue` | GET: the research queue and its results; POST `{symbol, on}` adds / removes a stock (starts a background test), `{clear: true}` empties it |
| POST | `/api/research/queue/run` | Re-test every queued stock in the background |
| GET | `/api/dayscore/stock/<symbol>` | One stock's Score Lab detail: row, last 40 trades, `chart` data and the plain-English `summary` |
| GET | `/api/investing-engine` | Investing.com engine status |
| POST | `/api/investing-engine/set` | Choose built-in or Scrapling engine |
| POST | `/api/investing-engine/test` | Test one request |
| POST | `/api/investing-engine/update` | Bulk update signals |
| GET | `/api/settings/export/<int:pid>` | Download every Auto-Trading, Horizon, Asad and Risk & Costs setting of a profile as one JSON file |
| POST | `/api/settings/import/<int:pid>` | Restore settings from such a file (`{data}`); on / off switches and secrets are never imported |
| GET | `/api/settings` | GET / POST application settings (`config.DEFAULT_SETTINGS`) |
| POST | `/api/settings` | GET / POST application settings (`config.DEFAULT_SETTINGS`) |
| GET | `/api/status` | Header chips: market open, company count, signal source |
| GET | `/api/stocks/top` | Top-10 lists (Best set-ups, Speculative, Most traded, Gainers, Losers) |
| GET | `/api/stock/<symbol>` | Stock Detail page data |
| GET | `/api/symbolmap` | GET: PSX to Investing.com mapping list; POST: set one mapping |
| GET | `/api/symbolmap/suggest` | Closest Investing.com pages for a symbol |
| POST | `/api/symbolmap/test` | Test a mapping |
| POST | `/api/symbolmap/clear` | Clear a mapping |
| GET | `/api/symbolcatalog/export` | Export the symbol catalog |
| POST | `/api/symbolcatalog/import` | Import a catalog |
| POST | `/api/symbolmap/autofill` | Auto-match every company |
| GET | `/api/urls` | GET / POST the URL manager list |
| POST | `/api/urls` | GET / POST the URL manager list |
| POST | `/api/urls/reset` | Reset URL overrides |
| POST | `/api/urls/test` | Test one URL |
| POST | `/api/symbolmap` | GET: PSX to Investing.com mapping list; POST: set one mapping |
| POST | `/api/companies/custom` | 'Add custom company URL': link an Investing.com equity page to a PSX symbol and verify it. |

### 15.2 Mobile API (`mobile.py`)

| Method | Path | Token scope (read = any valid token) |
|---|---|---|
| GET | `/api/m/v1/ping` | read |
| GET | `/api/m/v1/profiles` | read |
| GET | `/api/m/v1/profiles/<int:pid>` | read |
| GET | `/api/m/v1/profiles/<int:pid>/dashboard` | read |
| GET | `/api/m/v1/profiles/<int:pid>/holdings` | read |
| GET | `/api/m/v1/profiles/<int:pid>/day-range` | read |
| GET | `/api/m/v1/profiles/<int:pid>/trades` | read |
| GET | `/api/m/v1/profiles/<int:pid>/realized` | read |
| GET | `/api/m/v1/profiles/<int:pid>/performance` | read |
| GET | `/api/m/v1/profiles/<int:pid>/ledger` | read |
| GET | `/api/m/v1/stocks` | read |
| GET | `/api/m/v1/stocks/<symbol>` | read |
| GET | `/api/m/v1/stocks/<symbol>/history` | read |
| GET | `/api/m/v1/stocks/<symbol>/detail` | read |
| GET | `/api/m/v1/profiles/<int:pid>/orders/preview` | read |
| POST | `/api/m/v1/profiles/<int:pid>/orders` | trade |
| GET | `/api/m/v1/profiles/<int:pid>/price-orders` | read |
| GET | `/api/m/v1/profiles/<int:pid>/price-orders/check` | read |
| POST | `/api/m/v1/profiles/<int:pid>/price-orders` | trade |
| DELETE | `/api/m/v1/profiles/<int:pid>/price-orders/<int:order_id>` | trade |
| GET | `/api/m/v1/notifications` | read |
| POST | `/api/m/v1/push/register` | read |
| DELETE | `/api/m/v1/push/register` | read |
| GET | `/api/m/v1/price-alerts` | read |
| POST | `/api/m/v1/price-alerts` | read |
| DELETE | `/api/m/v1/price-alerts/<int:alert_id>` | read |
| POST | `/api/m/v1/uploads` | read |
| GET | `/api/m/v1/uploads` | read |
| GET | `/api/m/v1/uploads/<name>` | read |
| DELETE | `/api/m/v1/uploads/<name>` | read |
| GET | `/api/m/v1/openapi.json` | read |
| GET | `/api/m/v1/health` | public |

## 16. Front end (`templates/index.html`)

One page, one `<script>`. **Portfolio strip** (`#pw`, about 23% of a 900 px screen; `pwRender`, `pwTick`, `pwDraw`): six scorecards (Net Value, Invested, Cash, Profit, Loss, Realized Today) and a Chart.js chart. `pwTick` re-reads `GET /api/portfolio/<pid>` every 5 s (not while the tab is hidden), `pwStatus` reads `GET /api/status` every 20 s for the LIVE / DELAYED / MARKET CLOSED / DEMO DATA badge and the last quote time, and `pwClock` updates the "synced Ns ago" text every second. Figures count up to the new value (`pwSet`), flash green / red (a falling loss is green), show the change, and keep a 60-point sparkline per card. The chart reads `GET /api/performance/<pid>?period=day` (the same rebuild as the Performance tab, refreshed every 5 minutes), drops weekends (except today) and keeps the last 5 days (`equity`, `invested`, `unrealized_profit`, `unrealized_loss`); the last point is overwritten by the live scorecard and the chart is updated in place (`ch.update()`), rebuilt only when the type or the ticked series change. Bar / Line / Combo / Donut and the series ticks, and **Hide / Show** (a one-line live summary), are remembered in `localStorage` keys `psx_pw_open`, `psx_pw_type` and `psx_pw_ser`. Top navigation (`#groups`): **Trade** (Opportunities, Stock Detail), **My Money** (Profiles & Buying, Portfolio & Trade History, Timeline, Ledger, Performance Chart), **Research** (Score Lab, Market Data (NCCPL)), **Settings** (Autopilot Settings, Data Sources, Mobile API) and **Tutorial** (the searchable operator manual). `openTab(t)` switches sections (`#t-<tab>`) and loads their data; the URL hash remembers the tab.

Global state `S = {profiles, pid, opp, pf, settings, hzf (horizon filter)}`; helpers `api()` (adds the CSRF header), `act()` (toast on error), `fmt`, `pl`, `esc`. Key renderers: `renderOpp` / `oppRow` (the unified Opportunities table with horizon pills `All | Short-Term | Medium-Term | Long-Term | Waiting for BUY | Watchlist`, **Watch** and **+ Research** toggle buttons), `hzBadge`, `zoneChip`, `renderLab` / `drawLabTable` / `showLabStock` (drill-down: `svgBandChart`, `svgCumChart`, verdict callout, More Detail), `labQueueRefresh` / `drawLabQueue` (research queue tags and table), `scBody` (Auto-buy settings), `tutFilter` (Tutorial search). Charts are plain inline SVG built in JavaScript; the light theme and card styling come from CSS variables at the top of the file.

## 17. Testing

`tests/test_core.py` holds every test (`Base` sets `PSX_DEMO=1` and a temporary `PSX_HOME`; demo stocks are `DEM01`...`DEM33`). Run `python -m pytest tests -q -p no:cacheprovider`, or `python -m unittest discover -s tests -t .`. Tests that pin page behaviour read `index.html` and assert on its source; tests that depend on this document (every table, route and module must be listed here) read `SYSTEM_ARCHITECTURE.md`.

## 18. Rules of thumb for an AI assistant changing this code

1. Keep money in integer paisa; round only for display.
2. A change to Score Lab rules must change `dayscore.RULES` so old reports are cleared and re-run.
3. Anything that buys must go through `trading.place_order`; anything that reads a score for a decision must say which of the four scores it uses (section 9).
4. A horizon badge may only be active when the verdict is BUY or STRONG BUY (`horizon.align`).
5. Background jobs report through status objects or `kv` keys; never block a request on a network call that can hang.
6. New dashboard routes use `@app.get/post` + `@api`; new tables go in `db.SCHEMA` with `CREATE TABLE IF NOT EXISTS`; update this document (the consistency test fails when a table, route or module is missing).
7. Never reproduce third-party site content beyond the fields parsed; respect each source's back-off.
