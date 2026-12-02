# PSX Manual-Stock Agent: build specification

A separate program that looks after the stocks in a PSX profile that you manage by hand. It reads data through the project's Mobile API, asks a local LLM (Ollama on your GTX 970) for a decision, checks that decision with plain rules, records it in its own journal, later marks the decision right or wrong, and uses those marks to make its next decisions better.

Simulated money only. Nothing here is investment advice.

---

## 0. In one page

| Question | Answer |
|---|---|
| What does it look after? | Only holdings the API tags `owner = "manual"` (bought by hand). Stocks owned by Auto-buy or by Asad are never touched. |
| Where does it live? | Its own folder and its own SQLite journal, outside the PSX project. It talks to the project only through the HTTP API. |
| What does it decide? | For each manual stock: `HOLD`, `SELL_PART`, `SELL_ALL` or `BUY_MORE`, with a confidence, a time horizon and a stop price. |
| Who actually decides? | The LLM proposes. A deterministic guard layer can veto or shrink the proposal. A rules-only baseline runs next to it so we can measure whether the LLM adds anything. |
| How does it mark a decision? | After 1, 5 and 10 trading days it compares what the stock did with what each alternative action would have earned, fees included. Label: `RIGHT`, `WRONG` or `NEUTRAL` (the move was too small to mean anything). |
| How does it improve? | Five layers, none of them fine-tuning: calibration of its own confidence, a memory of similar past cases, a small statistical model as second opinion, a short "playbook" of rules that earned their place, and prompt versions that are tested in shadow before they go live. |
| First 30 days | `observe` mode: it writes decisions and marks them, and places no orders. |
| What was added to the PSX project for this? | New API endpoints and a new token type. See section 4. They are already built and tested. |

Honest expectation: a 3B-class model is weak at arithmetic and easily talked into things. That is why every number is computed in code, the LLM only weighs the evidence, and the journal measures whether it beats a simple rules-only baseline. If it does not, the agent keeps using the baseline and says so in the report.

---

## 1. Goal, scope, non-goals

**Goal.** For each stock you bought by hand, decide once or twice a day whether to hold, trim, sell or add, explain why in one or two lines, and keep a scored record of how good those decisions were.

**In scope**
- Read-only use of profile, holdings, price history, indicators, today's price range and market status.
- Optional orders (mode `act`) through a token that the server restricts to manual stocks.
- A journal, a marking job, a learning job and a report.

**Not in scope**
- Opening positions in stocks you do not hold. The agent token cannot do it.
- Touching Auto-buy or Asad stocks.
- Changing profile settings, limits or tokens. The API does not allow it.
- Fine-tuning the LLM. A GTX 970 cannot do it. The journal can export a dataset for later use on a bigger GPU.
- Real money. Orders are simulated.

**Why it is a separate program.** You can stop, replace or break it without touching the trading app. The API is the only contract.

---

## 2. Architecture

```
                     PSX project (192.168.10.4:8501)
                     /api/m/v1  (Mobile API, bearer token)
                                   ^
                                   | HTTPS or LAN HTTP, token in an environment variable
                                   |
 +-----------------------------------------------------------------------+
 |  psx-manual-agent (this program)                                       |
 |                                                                        |
 |  client.py      API wrapper: retries, timeouts, client_id for orders   |
 |  snapshot.py    builds one compact JSON per stock; derives all numbers  |
 |  baseline.py    rules-only decision (the yardstick)                     |
 |  memory.py      similar past cases, playbook, calibration lookups       |
 |  llm.py         Ollama call with a JSON schema, validation, retries     |
 |  guard.py       hard rules: veto, shrink, mode limits                   |
 |  journal.py     SQLite: decisions, outcomes, lessons, versions          |
 |  evaluator.py   marks decisions RIGHT / WRONG / NEUTRAL                 |
 |  learner.py     calibration, stat model, playbook, shadow tests         |
 |  runner.py      the loop, scheduling, health checks                     |
 |  report.py      daily and weekly text report                            |
 +-----------------------------------------------------------------------+
                                   |
                                   v
                     Ollama on localhost:11434 (GTX 970, one model loaded)
```

Suggested folder layout:

```
psx-manual-agent/
  config.toml            hard limits and settings (the learner may never edit this file)
  agent/                 the modules above
  prompts/               versions/v001.txt, v002.txt ...  (live and shadow)
  playbook/              playbook.md  (current rules, each with its evidence)
  data/journal.sqlite    the journal
  reports/               daily and weekly reports
  tests/
```

Language: Python 3.11 or newer, packages `requests` and (optional) `numpy`. Everything else is the standard library.

---

## 3. Hardware and the local LLM

**Your card.** The GTX 970 is Maxwell, compute capability 5.2. Ollama's GPU page lists compute capability 5.0 and above as supported, and lists the GTX 970 under 5.2. The page also says cards from 5.0 to 6.2 need NVIDIA driver 570 or newer, so update the driver first and check the current page before you install. Maxwell is old, so once everything works, note the Ollama version and do not upgrade without testing.

**The memory limit.** The card has 4 GB, but the last 0.5 GB of a GTX 970 is slower, and Windows takes some for the display if the card drives your monitor. Plan for about 3 GB usable: model file about 2 GB, context cache a few hundred MB.

**Model choice (all at Q4_K_M, the default Ollama download)**

| Model (`ollama pull ...`) | File size | Use |
|---|---|---|
| `qwen2.5:3b` | about 1.9 GB | Start here. Good at following instructions and producing JSON. |
| `llama3.2:3b` | about 2.0 GB | Challenger. Run it in shadow against Qwen and keep whichever scores better. |
| `phi3.5` (3.8B) | about 2.2 GB file, about 3 GB in use | Possible but tight. Try only if the first two spill to CPU. |
| `qwen2.5:1.5b` | about 1 GB | Fallback if a 3B model does not fit entirely on the GPU. |

Avoid models that "think" at length (reasoning variants). They are slow on this card and add nothing to a decision that is mostly numbers.

**Settings that keep it inside 4 GB**

```
OLLAMA_NUM_PARALLEL=1           one request at a time
OLLAMA_MAX_LOADED_MODELS=1      never two models at once
OLLAMA_KEEP_ALIVE=10m           stay loaded between stocks, free the card later
```

Per request: `num_ctx` 4096 (about 450 MB of cache for a 3B model), `temperature` 0, a fixed `seed`, `num_predict` about 220. The prompt budget is about 1500 tokens, so a decision for one stock fits easily. One stock per request, never a whole portfolio in one prompt.

**Check it really runs on the GPU.** After one request, run `ollama ps`. The processor column should say `100% GPU`. If it shows a CPU share, reduce `num_ctx` to 3072, close GPU-hungry programs, or drop to the 1.5B model.

**Speed.** Measure it on your machine with `ollama run qwen2.5:3b --verbose` and read the prompt and generation rates. Target: under 20 seconds per decision. With 5 to 15 manual stocks and two decision rounds a day, that is no problem.

---

## 4. The project API (what the agent uses)

Base URL: `http://192.168.10.4:8501/api/m/v1`. Header on every call: `Authorization: Bearer psx_...`.
Use the LAN address. The public address on port 84 is plain HTTP, so a token sent there can be read by anyone on the path.

### 4.1 Create the agent's token

Dashboard, Mobile API page, **Type: "Trade manual stocks only (for an agent)"**, name it `manual-agent`, copy the token once. Put it in an environment variable (`PSX_TOKEN`), never in a file you share.

| Token type | Can read | Can trade |
|---|---|---|
| View only | yes | no |
| View and trade | yes | any stock the profile holds, or any stock |
| **Trade manual stocks only** | yes | **only stocks the profile holds and manages by hand.** Anything else gets HTTP 400 with the reason. Selling the last share closes the holding, after which the token cannot buy it back. |

For the first 30 days, use a **View only** token in `observe` mode. Switch to the manual-only token when you move to `act`.

### 4.2 Endpoints

Already in the project before: `ping`, `profiles`, `profile`, `dashboard`, `holdings`, `trades`, `ledger`, `stocks`, `stock`, `stock detail`, `order preview`, `order`, `notifications`.
**New or changed for this agent** are marked NEW.

| Purpose | Call | Notes |
|---|---|---|
| Is the token good? | `GET /ping` | Returns `scope`. The agent must stop if the scope is not what the config expects. |
| Profile and limits | `GET /profiles/{id}` | `limits.max_profit_pct`, `limits.max_loss_pct`, `limits.max_alloc_pct`, `autopilot.manage_manual`, `paused`. |
| Market status and indices | `GET /profiles/{id}/dashboard` | `status.market_open`, KSE-100 level and change. |
| **Manual holdings** | `GET /profiles/{id}/holdings?owner=manual` | NEW filter. `owner` is `manual`, `auto` or `asad`. Each row has shares, average cost, price, P/L, weight, verdict, RSI, MACD. |
| **Price history and indicators** | `GET /stocks/{symbol}/history?days=120` | NEW. Daily closes and volume, plus SMA 20/50/200, EMA 12/26, RSI14, MACD, volatility, 20-day support and resistance, 52-week range, 1/5/20/60-day returns, volume against its 20-day average. Daily closes only: open, high and low of past days are not stored. |
| **Today's range** | `GET /profiles/{id}/day-range?owner=manual` | NEW. PSX circuit limits (fixed at the open), the day's low and high so far, where the price sits, and whether the profile's profit target and loss limit can trigger today. |
| Fuller stock page | `GET /stocks/{symbol}/detail` | Fundamentals (P/E, payouts, financials), PSX day range, 52-week range, circuit, Investing.com technical verdict. Slow, so call it once a day per stock. |
| Check an order | `GET /profiles/{id}/orders/preview?symbol=&side=&shares=` | Price, fee, total, `ok`, `problems`. Always call before an order. |
| Place an order | `POST /profiles/{id}/orders` | Body: `side`, `symbol`, `shares`, `client_id`, **NEW optional `reason`** (up to 200 characters, shown in the trade history). |
| What really happened | `GET /profiles/{id}/trades?limit=50` | Trades with `source` (`MANUAL`, `AUTOPILOT`, `GUARDRAIL`, `ASAD`) and `reason`. |

**Orders are safe to retry.** `client_id` must be 8 to 64 letters, digits, `-` or `_`. Use `agent-<decision id>`. If a call drops, send the same body with the same `client_id` and the server replays the answer instead of trading twice. Limit: 20 orders a minute per token.

**Orders from the agent are marked `MANUAL`.** The stock stays "manual", so Auto-buy and Asad leave it alone.

**One conflict to check at start-up.** If `autopilot.manage_manual` is `true`, the project's own autopilot may also sell manual stocks. Two managers on one stock is exactly what we want to avoid. The agent must warn and run in `observe` mode until you switch that setting off.

### 4.3 Minimal client

```python
import os, requests

BASE = "http://192.168.10.4:8501/api/m/v1"
S = requests.Session()
S.headers["Authorization"] = "Bearer " + os.environ["PSX_TOKEN"]

def get(path, **params):
    r = S.get(BASE + path, params=params, timeout=30)
    r.raise_for_status()
    return r.json()

print(get("/ping"))
pid = get("/profiles")["profiles"][0]["id"]
manual = get(f"/profiles/{pid}/holdings", owner="manual")["holdings"]
hist = get(f"/stocks/{manual[0]['symbol']}/history", days=120)
```

PowerShell check: `Invoke-RestMethod -Uri http://192.168.10.4:8501/api/m/v1/ping -Headers @{Authorization="Bearer $env:PSX_TOKEN"}`.

### 4.4 Error handling

| HTTP | Meaning | Agent action |
|---|---|---|
| 401 | bad or revoked token | stop, alert, do not retry |
| 403 | token cannot trade | stay in `observe`, alert |
| 400 | refused with a reason in `error` | log the reason in the decision, do not retry the same order |
| 429 | too many failed attempts | wait 15 minutes |
| timeout or 5xx | server busy or restarting | retry up to 3 times with 5, 20, 60 second pauses, then skip this round |

Any data older than 15 minutes during market hours (`price_time`) means `data_stale`: the decision is forced to `HOLD` and flagged.

---

## 5. The run loop

**When it decides.** The market runs Monday to Thursday 09:15 to 15:30 and Friday 09:15 to 12:00 and 14:30 to 16:30 (check `status.market_open` rather than trusting this).

| Round | Time (PKT) | What |
|---|---|---|
| Morning | 09:45 | One decision per manual stock, after the open has settled. |
| Afternoon | 14:45 | Second decision, before the close. |
| Event | any time in market hours | Extra decision for a stock when: price moved 3% or more since its last decision, the price is within 1% of a circuit limit, or the loss reached 70% of `max_loss_pct`. At least 2 hours between decisions on one stock. |
| Evening | 17:00 | Marking job (section 9), then the report. |
| Weekly | Saturday 10:00 | Learning job (section 10). |

**One round, step by step**

```
1. GET /ping                                  -> scope as expected? else stop
2. GET /profiles/{id}                         -> paused? manage_manual? limits
3. GET /profiles/{id}/dashboard               -> market_open? indices
4. GET /profiles/{id}/holdings?owner=manual   -> the stocks to look after
5. GET /profiles/{id}/day-range?owner=manual  -> circuit and day range
for each stock:
6.    GET /stocks/{symbol}/history            -> indicators
7.    snapshot = build_snapshot(...)          (all numbers computed in code)
8.    base = baseline(snapshot)               (rules only)
9.    memory = recall(snapshot)               (similar cases, playbook, calibration)
10.   proposal = ask_llm(snapshot, memory)    (JSON, schema enforced)
11.   final = guard(proposal, base, snapshot, mode)
12.   save decision (everything above) to the journal
13.   mode act and final is not HOLD:  preview -> order -> save order id
14.   mode suggest: put it in the report
```

Every step that can fail has a fallback. The rule is: **if anything is missing, uncertain or stale, the answer is HOLD.**

---

## 6. The snapshot (what the LLM sees)

Compute every number in code. The LLM never calculates. Keep it small (about 40 numbers) and in one JSON object.

```json
{
  "symbol": "EFERT", "profile": {"max_loss_pct": 10, "max_profit_pct": 20, "max_alloc_pct": 20},
  "position": {"shares": 1000, "avg_cost": 220.07, "price": 224.5, "pl_pct": 2.01,
               "weight_pct": 19.6, "days_held": 21},
  "today": {"change_pct": 0.8, "circuit_low": 202.05, "circuit_high": 246.95,
            "day_low": 223.1, "day_high": 225.9, "to_upper_limit_pct": 10.0,
            "to_lower_limit_pct": 10.0, "loss_limit_can_trigger_today": true,
            "profit_target_can_trigger_today": false},
  "trend": {"vs_sma20_pct": 1.4, "vs_sma50_pct": 2.6, "vs_sma200_pct": 9.3,
            "sma50_vs_sma200": "above", "rsi14": 58.2, "macd": 1.1,
            "return_5d_pct": 2.1, "return_20d_pct": 5.4, "return_60d_pct": 9.9},
  "range": {"support_20d": 214.0, "resistance_20d": 226.8, "from_52w_high_pct": -2.8},
  "risk": {"volatility_pct": 1.4, "avg_daily_move_pct": 1.1, "volume_vs_avg": 1.28},
  "signals": {"investing_verdict": "BUY", "ma_buy": 9, "ma_sell": 3},
  "market": {"kse100_change_pct": 0.38, "market_open": true},
  "data_age_min": 4
}
```

Derived in code from the API answers: `vs_smaXX_pct` = price against the average, `days_held` from the trades list, `weight_pct` from holdings, `to_upper_limit_pct` from `day-range`. Never send raw bar lists to the LLM. If you want a chart, send the last 10 closes as a short array.

**Replay mode** (section 10) can only use price-derived fields. Remove `signals`, fundamentals and anything that was not known on that day. Otherwise the agent learns from information it could not have had.

---

## 7. The decision

### 7.1 Output contract

Send this JSON schema in the `format` field of `POST http://localhost:11434/api/chat`, with `stream: false` and `options: {temperature: 0, seed: 7, num_ctx: 4096, num_predict: 220}`. Ollama's structured-output feature enforces the shape, and a low temperature keeps it reliable.

```json
{
  "type": "object",
  "properties": {
    "action":       {"type": "string", "enum": ["HOLD", "SELL_PART", "SELL_ALL", "BUY_MORE"]},
    "size_pct":     {"type": "integer", "minimum": 0, "maximum": 100},
    "confidence":   {"type": "integer", "minimum": 0, "maximum": 100},
    "horizon_days": {"type": "integer", "enum": [1, 5, 10]},
    "stop_price":   {"type": ["number", "null"]},
    "risk_flag":    {"type": "string", "enum": ["none", "near_circuit", "gap_risk", "low_liquidity", "data_stale"]},
    "reasons":      {"type": "array", "maxItems": 3, "items": {"type": "string", "maxLength": 120}}
  },
  "required": ["action", "size_pct", "confidence", "horizon_days", "stop_price", "risk_flag", "reasons"]
}
```

`size_pct` means: for `SELL_PART`, the share of the position to sell (25, 50 or 75); for `BUY_MORE`, the extra amount as a share of the current position (the guard caps it); for `HOLD` and `SELL_ALL`, 0 and 100 are filled in by code.

### 7.2 Prompt (version 1, stored as `prompts/v001.txt`)

System message:

```
You look after one stock that a person holds in a simulated PSX portfolio.
You receive facts as JSON. Use only numbers that appear in the JSON. Never invent a number.
Choose exactly one action: HOLD, SELL_PART, SELL_ALL or BUY_MORE.
Rules of thumb you must follow:
- If data_age_min is above 15, or anything important is missing, choose HOLD with risk_flag data_stale.
- A stock close to a circuit limit may not be sellable or buyable: set risk_flag near_circuit.
- Prefer HOLD unless the facts clearly support a change. A change must be explained by at least two facts.
- confidence is your honest chance (0 to 100) that the action beats HOLD over horizon_days.
- reasons: at most 3 short sentences, each quoting a number from the JSON.
- stop_price: the price at which your view is wrong, or null.
Playbook (rules that have worked in past decisions):
{playbook}
```

User message:

```
FACTS:
{snapshot_json}

SIMILAR PAST CASES (computed from the journal, not opinions):
{memory_summary}

BASELINE RULES SAY: {baseline_action}
Answer with the JSON object only.
```

`{memory_summary}` is a few lines of computed statistics such as: *"In 7 similar past situations: HOLD was right 4 times, wrong 2, neutral 1. SELL_PART was right 1 of 2. Average 5-day move afterwards: +0.9%."* The numbers come from code (section 10, layer 2), not from the LLM.

### 7.3 After the answer

1. Parse and validate against the schema. If invalid, retry once with the error message appended. If still invalid, the decision is `HOLD`, flag `data_stale`, and the journal records `llm_failed`.
2. **Number check:** every number quoted in `reasons` must appear in the snapshot (allow rounding). If not, drop the reasons text and cut the confidence by 20 points. Small models invent numbers. This catches it.
3. Pass to the guard.

---

## 8. The guard layer (hard rules)

The guard is plain code. It runs after the LLM and can only make the outcome safer, never riskier. Values live in `config.toml` and the learner cannot edit them.

| # | Rule | Default |
|---|---|---|
| G1 | Mode `observe`: never send an order. Mode `suggest`: never send an order, write it in the report. | on |
| G2 | Refuse to act if `paused` is true, the market is closed, or `data_age_min` is above 15. | on |
| G3 | If `autopilot.manage_manual` is true, force `observe`. | on |
| G4 | `SELL_PART`: size is 25, 50 or 75 only. `SELL_ALL` is allowed only if confidence is 70 or more, or the loss is at or beyond `max_loss_pct`. | on |
| G5 | `BUY_MORE`: disabled until you set `allow_buy_more = true`. When enabled, at most 25% of the current position, at most 5% of equity, and the stock's weight may not exceed `max_alloc_pct`. | off |
| G6 | A stock within 1% of a circuit limit: no order in the direction that cannot fill. | on |
| G7 | One order per stock per day. At most 3 orders per profile per day. | on |
| G8 | Minimum calibrated confidence to act (section 10, layer 1): 55%, and at least 10 earlier decisions in that confidence bucket. Otherwise the decision is downgraded to suggestion only. | on |
| G9 | The stat model (layer 3) vetoes: if it says downside risk is 65% or more, `BUY_MORE` becomes `HOLD`. | on |
| G10 | If the LLM says `HOLD` and the baseline says `SELL_ALL` and the loss is at or beyond `max_loss_pct`, raise an ALERT in the report. Never silently ignore a breach of your own limit. | on |
| G11 | Disagreement with the baseline: when the LLM wants to trade and the baseline says `HOLD`, require 10 more confidence points. | on |
| G12 | Kill switch: if the last 20 live marked decisions have a negative average edge versus the baseline, drop back to `observe` and alert. | on |

Each decision stores which guard rules fired (`guard_json`), so the report can say "the LLM wanted to sell 50%; G8 downgraded it to a suggestion."

---

## 9. The journal and how decisions are marked

### 9.1 Journal tables (SQLite)

```sql
CREATE TABLE decisions (
  id            INTEGER PRIMARY KEY,
  ts            TEXT NOT NULL,            -- ISO time, PKT
  source        TEXT NOT NULL,            -- 'live' or 'replay'
  mode          TEXT NOT NULL,            -- observe | suggest | act
  profile_id    INTEGER NOT NULL,
  symbol        TEXT NOT NULL,
  prompt_ver    TEXT NOT NULL,
  model         TEXT NOT NULL,
  snapshot_json TEXT NOT NULL,            -- exactly what the LLM saw
  features_json TEXT NOT NULL,            -- the numeric vector used for similarity and the stat model
  llm_raw       TEXT,                     -- raw answer, for debugging
  action        TEXT NOT NULL,            -- the LLM proposal
  size_pct      INTEGER, confidence INTEGER, horizon_days INTEGER,
  stop_price    REAL, risk_flag TEXT, reasons_json TEXT,
  baseline_action TEXT NOT NULL,
  stat_p_down   REAL,                     -- layer 3, may be NULL early on
  calibrated_p  REAL,                     -- layer 1, may be NULL early on
  guard_json    TEXT,                     -- rules that fired
  final_action  TEXT NOT NULL,            -- what the agent really did or suggested
  final_size_pct INTEGER,
  price0        REAL NOT NULL,            -- price at decision time
  order_client_id TEXT, order_trade_id INTEGER
);

CREATE TABLE outcomes (
  decision_id   INTEGER NOT NULL REFERENCES decisions(id),
  horizon       INTEGER NOT NULL,         -- 1, 5 or 10 trading days
  evaluated_at  TEXT NOT NULL,
  price_h       REAL NOT NULL,
  ret_pct       REAL NOT NULL,            -- move from price0 to price_h
  mae_pct       REAL, mfe_pct REAL,       -- worst and best close in between, vs price0
  fee_pct       REAL NOT NULL,
  noise_band_pct REAL NOT NULL,
  label         TEXT NOT NULL,            -- RIGHT | WRONG | NEUTRAL
  edge_pp       REAL NOT NULL,            -- chosen action vs HOLD, percentage points of the position
  baseline_edge_pp REAL NOT NULL,         -- the same for the baseline's action
  stop_hit      INTEGER,
  PRIMARY KEY (decision_id, horizon)
);

CREATE TABLE lessons (
  id INTEGER PRIMARY KEY, decision_id INTEGER, created TEXT,
  text TEXT NOT NULL, tags_json TEXT
);

CREATE TABLE playbook_rules (
  id INTEGER PRIMARY KEY, text TEXT NOT NULL, created TEXT,
  status TEXT NOT NULL,                   -- shadow | live | retired
  evidence_n INTEGER DEFAULT 0, hits INTEGER DEFAULT 0
);

CREATE TABLE versions (
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL,   -- prompt | playbook | params | model
  name TEXT NOT NULL, content TEXT NOT NULL, status TEXT NOT NULL,  -- shadow | live | retired
  created TEXT, promoted TEXT, stats_json TEXT
);

CREATE TABLE runs (id INTEGER PRIMARY KEY, ts TEXT, kind TEXT, ok INTEGER, note TEXT);
```

Keep the `snapshot_json` of every decision. It is the raw material for everything the agent learns, and you can re-score or re-prompt old decisions without calling the API again.

### 9.2 When a decision is marked

A decision is marked when the horizon has passed in **trading days**, using the stored daily bars from `/stocks/{symbol}/history` (the bar after the decision date counts as day 1). The evaluation job runs every evening and handles horizons 1, 5 and 10. The **primary label is at 5 days** (or the decision's own `horizon_days` if it is 1 or 10). Never mark early, and ignore provisional bars (today's unfinished day).

### 9.3 What "right" means

Let `r` be the stock's move from `price0` to the close at the horizon, in percent. Let `f` be the round-trip trading cost as a percent of the traded value (take it from an order preview: `fee / gross`). Measure everything as a percentage of the position's value at decision time, with cash earning 0 over a short horizon.

| Action | Result `u` in percentage points |
|---|---|
| HOLD | `r` |
| SELL_ALL | `-f` |
| SELL_PART(q) | `(1 - q) * r - q * f` |
| BUY_MORE(q) | `(1 + q) * r - q * f` |

`edge_pp = u(chosen) - u(HOLD)`. This is the value the decision added compared with doing nothing, and it is the number that skill is measured by.

**Noise band.** A move that small says nothing about the decision:
`noise_band = max(2 * f, 0.5 * daily_volatility * sqrt(H))`, where `daily_volatility` is the stock's `volatility_pct` at decision time and `H` the horizon in days.

**Label.** If `|r| < noise_band`, the label is `NEUTRAL` for every action: the market did not say anything. Otherwise:

| Chosen action | RIGHT if | WRONG if |
|---|---|---|
| HOLD | `r > noise_band` | `r < -noise_band` (it should have sold) |
| SELL_PART, SELL_ALL | `r < -noise_band` | `r > noise_band` (it missed a gain) |
| BUY_MORE | `r > noise_band` | `r < -noise_band` |

`NEUTRAL` rows stay in the journal and the report but are left out of hit rates. Without that rule, HOLD would be "right" most of the time just because stocks usually do not move much, and the scoreboard would flatter the agent.

Worked example. EFERT at 224.50, `f = 0.15%`, volatility 1.4% a day, horizon 5 days: noise band = max(2 × 0.15 = 0.30, 0.5 × 1.4 × sqrt(5) = 1.57) = 1.57%.
The agent chose `SELL_PART 50%` (`q = 0.5`). Five days later the close is 218.0, so `r = -2.9%`. That is below `-1.57%`, so the label is `RIGHT`.
Result of the decision: `u = (1 - 0.5) × (-2.9) - 0.5 × 0.15 = -1.525`. Result of HOLD: `-2.9`. So `edge_pp = -1.525 - (-2.9) = +1.375`.

**Path checks stored alongside.** `mae_pct` and `mfe_pct` (worst and best close in the window) and `stop_hit` (did any close touch the decision's `stop_price`). They are not part of the label. The learner uses them to see whether the stops it suggests are useful.

**Edge cases the evaluator must handle**
- Holidays and missing bars: count trading bars, not calendar days.
- Corporate actions (bonus, split, dividend): the server already rescales older bars, so always fetch the history fresh when marking.
- Decisions that were suggestions only are marked the same way. That is how the agent learns before it is allowed to act.
- If the stock was sold by someone else before the horizon, still mark the decision against the market, and record the actual trade separately from `/trades`.

### 9.4 Independence

Two decisions on the same stock in the same week are not independent. For any statistic that claims confidence, **count at most one decision per stock per 5 trading days**. Otherwise a handful of lucky weeks looks like skill.

---

## 10. How the agent improves itself

The LLM weights never change. What changes is everything around it, in five layers. Each is simple, measurable and reversible.

### Layer 1. Calibration of its own confidence

Group labelled decisions by the LLM's confidence: 0-39, 40-59, 60-79, 80-100. For each group compute the hit rate (`RIGHT / (RIGHT + WRONG)`, ignoring `NEUTRAL`) with a Beta(2, 2) prior so small groups do not swing wildly. The **calibrated confidence** of a new decision is its group's hit rate. Guard G8 uses it. A model that says "85" and is right 52% of the time is treated as 52%.

### Layer 2. Memory of similar cases

Turn each decision's snapshot into a vector of about 20 standardised features (distance to the averages, RSI, returns, volatility, position P/L, weight, distance to limits). For a new snapshot find the 5 to 10 nearest past cases (Euclidean distance). Weight them: live cases twice a replay case, same stock 1.5 times, and older cases less (half-life 90 days). Summarise **in code** how each action did in those cases (right, wrong, neutral, average move) and put the summary in the prompt (section 7.2). This is the main way the agent learns from experience, and the numbers are exact because the LLM does not compute them.

### Layer 3. A small statistical second opinion

Once there are about 100 labelled decisions, train a logistic regression (L2 regularised) on the feature vectors to predict `P(r < -noise_band)`, the chance of a clear fall, and `P(r > noise_band)`. Retrain weekly, validate walk-forward (train on the past, test on the next block, never shuffle). Use it only for vetoes and for the report (guard G9, G10). If its walk-forward accuracy is not above the trivial "always predict the majority" rate, switch it off and say so.

### Layer 4. The playbook (short rules that earned their place)

Each week the LLM reads the week's labelled decisions in batches of 10, with the features and outcomes, and writes lessons as one sentence each: *"When RSI was above 70 and price was more than 8% above the 20-day average, holding lost money 4 of 5 times."* Lessons are stored (`lessons`), then grouped. A candidate rule enters the playbook as `shadow`. It is **checked in code against the journal**: count how many past cases match its condition and how often it held. A rule is promoted to `live` only with at least 15 matching independent cases and a hit rate of 60% or more. A live rule that falls below 45% over its last 15 matching cases is retired. The live playbook is capped at 12 rules and about 250 tokens. Because the LLM only proposes wording and the code checks the evidence, a wrong "insight" cannot get in.

### Layer 5. Versioned prompts, shadow tests and promotion

Everything the learner may change (prompt text, playbook, the number of similar cases shown, the model name, soft thresholds) is a **version**. A new version first runs in `shadow`: on every live decision it is also asked, the answer is journaled and marked, but never acted on. A version is promoted to `live` only when, over at least 30 independent decisions:
- its mean `edge_pp` is above the live version's, and
- the 90% bootstrap interval of the paired difference is above zero, and
- it fired no more hard-rule violations and had no larger worst loss.

Every promotion is logged with its numbers. One command rolls back to the previous version. The same mechanism tests a different model (for example `llama3.2:3b` against `qwen2.5:3b`) fairly.

### What the learner may and may not change

| May change | May never change |
|---|---|
| Prompt text, playbook, memory settings, model choice, confidence thresholds inside the allowed ranges in `config.toml` | Anything in `config.toml` guard rules, the order caps, the mode, the token, the list of allowed actions. **Loosening a limit is a human decision.** Tightening is automatic. |

### Cold start: replay

On day one the journal is empty. Replay fixes that. For each manual stock, and for 20 to 30 other liquid symbols from `/stocks`, step back through the last 200 or more trading days: at each chosen date build the snapshot using only bars up to that date, ask the LLM, run the guard with mode `observe`, then mark the decision with the bars that followed. Mark these rows `source = 'replay'`. Rules:
- Use price-derived features only (no Investing verdict, no fundamentals, nothing that was not known then).
- Replay decisions count less in layer 2 and are excluded from the promotion tests in layer 5. Live decisions are the proof.
- About 300 to 600 replay decisions is a good start. At roughly 10 to 20 seconds each (measure yours), that is a few hours of overnight work.

### The baseline (the yardstick)

A rules-only policy, no LLM, so that "better than nothing" has a meaning:

```
SELL_ALL   if price < sma50 * 0.97 and macd < 0
SELL_PART  (50) if rsi14 > 75 and vs_sma20_pct > 8
BUY_MORE   if price > sma50 > sma200 and 45 <= rsi14 <= 65 and weight_pct < max_alloc_pct * 0.7
HOLD       otherwise
```

Two more yardsticks are scored on every decision: "always HOLD" (edge 0 by definition) and the baseline above. The report shows the LLM's average edge against both. If the LLM does not beat the baseline after 50 independent live decisions, the agent uses the baseline and flags it.

### Honest limits

- With 5 to 15 manual stocks and two rounds a day, expect roughly 20 to 40 independent marked decisions a month. That is why replay exists and why the promotion rules ask for 30.
- A result that looks good on few cases is probably luck. The agent reports the number of cases beside every percentage.
- Markets change. Old cases fade (half-life 90 days) and the kill switch (G12) exists for a reason.
- Past results do not predict the future.

---

## 11. Modes and the way to `act`

| Mode | Orders | Token | Stay here until |
|---|---|---|---|
| `observe` (default) | none | View only | at least 50 independent live marked decisions and 30 days |
| `suggest` | none, decisions appear in the report | View only | the LLM's mean edge beats the baseline with the 90% interval above zero, G12 never fired, no guard violation in the last 30 days |
| `act` | `SELL_PART`, `SELL_ALL` (and `BUY_MORE` only if you enable it) | Trade manual stocks only | you, deliberately. Switching back is automatic if G12 fires. |

Promotion between modes is **never automatic**. The report tells you the criteria are met. You change `mode` in `config.toml`.

---

## 12. Reports

**Daily (17:00).** Short, plain text. What it decided, what the guard changed, what it did, and what was marked today:

```
PSX manual agent - Wed 02 Dec 2026
Profile: Long-term PKR 1M (mode: observe)

Decisions today
  EFERT  09:45  HOLD (conf 62, calibrated 55)  "RSI 58.2 and price 2.6% above the 50-day average."
  EFERT  14:45  SELL_PART 50 (conf 71)  guard G8 downgraded to suggestion (bucket 60-79 has 6 cases)
  HUBC   09:45  HOLD (conf 58)  ALERT: loss 9.1% is close to your 10% limit

Marked today (5-day horizon)
  EFERT  25 Nov  HOLD  RIGHT   +2.4%   edge 0.0
  OGDC   25 Nov  SELL_PART  WRONG  +3.9%  edge -1.9

Scoreboard (live, independent decisions)
  n=34   LLM edge +0.42 pp   baseline edge +0.18 pp   hit rate 57%
```

**Weekly (Saturday).** Scoreboard by action, by confidence bucket and by stock; the calibration table; shadow versions and their numbers; playbook changes; any rule that was retired; whether the criteria for the next mode are met.

---

## 13. Setup on your Windows machine

1. **Driver.** Install an NVIDIA driver that Ollama's GPU page accepts for compute capability 5.2 (the page currently says 570 or newer for these cards; check it).
2. **Ollama.** Install from ollama.com. Set the three environment variables from section 3 (System, Environment Variables), then restart the Ollama service.
3. **Model.** `ollama pull qwen2.5:3b`. Test with `ollama run qwen2.5:3b --verbose`, then `ollama ps` in another window to confirm `100% GPU`.
4. **Python.** 3.11 or newer. `py -3.11 -m venv .venv`, activate, `pip install requests numpy`.
5. **Token.** Create the View only token (section 4.1). `setx PSX_TOKEN "psx_..."`.
6. **Config.** `config.toml`:

```toml
[api]
base_url = "http://192.168.10.4:8501/api/m/v1"
profile_ids = [1]            # the profile(s) to look after
[llm]
url = "http://localhost:11434"
model = "qwen2.5:3b"
num_ctx = 4096
seed = 7
[mode]
mode = "observe"             # observe | suggest | act   (changed by you only)
[guard]
min_calibrated_conf = 55
min_bucket_cases = 10
max_orders_per_stock_per_day = 1
max_orders_per_profile_per_day = 3
allow_buy_more = false
buy_more_max_position_pct = 25
buy_more_max_equity_pct = 5
data_stale_minutes = 15
[schedule]
morning = "09:45"
afternoon = "14:45"
evening = "17:00"
weekly = "Sat 10:00"
```

7. **Run.** Windows Task Scheduler: one task at 09:40 Monday to Friday that starts the runner and keeps it running until 17:30; one task for the weekly job. Log to `data/agent.log`. Test with `python -m agent.runner --once --dry-run` first.
8. **Replay overnight** once: `python -m agent.replay --days 250 --symbols auto`.

---

## 14. Safety checklist

- The token is in an environment variable, not in a file. LAN only, never the public HTTP address.
- The server restricts the agent token to manual stocks, so a bug or a bad LLM answer cannot reach Auto-buy or Asad stocks.
- The first 30 days place no orders.
- Every order needs a successful preview first, and a `client_id`, so retries cannot double-trade.
- The LLM cannot touch `config.toml`. The learner cannot loosen a limit.
- Missing, stale or invalid anything means HOLD.
- Kill switch G12 returns the agent to `observe` by itself.
- Revoke the token on the Mobile API page to stop the agent instantly.

---

## 15. Tests the agent project needs

| Area | Test |
|---|---|
| Evaluator | Hand-computed cases from section 9.3 (the worked example, every action, noise band, holiday gap, provisional bar ignored, horizon not reached). |
| Guard | Each of G1 to G12 has a test where it fires and one where it does not. The guard output can never be riskier than the proposal. |
| Schema | Invalid LLM output, missing fields, numbers not in the snapshot, empty answer, timeout: all end in `HOLD` and a journal row. |
| API client | 401, 403, 400, 429, timeout, retry then success, replayed order with the same `client_id`. |
| Look-ahead | A replay snapshot built for date D contains no bar after D (assert on the bar dates). |
| Memory | Nearest-neighbour returns the planted similar case; decay and live weighting work. |
| Learner | A playbook rule with too few cases is never promoted; a promotion needs the bootstrap interval above zero; rollback restores the earlier version. |
| End to end | Run against the project's demo mode (`PSX_DEMO=1`) with a fake LLM that returns scripted answers. |

---

## 16. Build order

| Step | Deliver | Done when |
|---|---|---|
| 1 | `client.py`, `snapshot.py`, `baseline.py`, config | `--once --dry-run` prints a snapshot and the baseline decision for each manual stock |
| 2 | `llm.py` with schema, validation, number check | 20 real decisions in a row parse without manual fixes; speed measured; `ollama ps` shows 100% GPU |
| 3 | `journal.py`, `guard.py`, `runner.py` | a full day runs in `observe` and writes decisions with guard results |
| 4 | `evaluator.py` | all section 9.3 tests pass; yesterday's decisions get marked correctly by hand-check on 5 cases |
| 5 | `report.py` | daily report reads clearly |
| 6 | Replay, layers 1 and 2 | 300 or more replay decisions marked; the prompt now carries similar-case statistics |
| 7 | Layers 3, 4, 5 | shadow testing runs; a first weekly report |
| 8 | `suggest` mode review, then (your decision) `act` | criteria in section 11 met |

A good first instruction for a coding assistant: *"Build step 1 and step 2 from this specification, with tests, in `psx-manual-agent/`. Use the API section exactly. Do not add features that are not in the document."*

---

## 17. Sources and what to re-check

- Ollama GPU support (compute capability 5.0 and above, GTX 970 listed at 5.2, driver requirement): https://docs.ollama.com/gpu . Re-check the driver number before installing.
- Ollama structured outputs (`format` with a JSON schema, low temperature advice): https://docs.ollama.com/capabilities/structured-outputs
- Model file sizes (Qwen 2.5 3B about 1.9 GB, Llama 3.2 3B about 2.0 GB, Phi-3.5 about 2.3 GB): third-party summaries such as https://needtoknowit.com.au/blog/best-ollama-models-to-download.md and https://insiderllm.com/guides/best-models-under-3b-parameters/ . Confirm on the model pages at ollama.com.
- Not verified on your machine: actual speed and whether a 3B model fits entirely in the GTX 970's memory with your display attached. Step 2 of the build order measures both.
