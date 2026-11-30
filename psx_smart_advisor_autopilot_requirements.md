# Project Requirements: PSX Smart Advisor & Autopilot Simulator

## 1. Executive Summary & Objective
Build a lightweight, deterministic **Pakistan Stock Exchange (PSX) Decision Support, Mock Trading Simulator, and Automated Autopilot Web Application** with **WhatsApp notifications (via WAHA)**.

The system is designed for a non-expert investor who wants clear, data-backed guidance on **where to invest**, **how to test strategies safely with virtual money (PKR)**, and **automated technical monitoring** without relying on heavy local LLMs.

---

## 2. Core Data Sources & Technical Analysis Engine
The platform must operate **100% dynamically**—discovering live PSX companies without hardcoded static stock lists—and compute or fetch real-time technical verdicts (`STRONG BUY`, `BUY`, `NEUTRAL`, `SELL`, `STRONG SELL`).

### 2.1 Macro Market Indices (Pakistan Stock Exchange)
Track overall market health across the major PSX and Islamic benchmarks:
* **Pakistan Indices Overview:** `https://www.investing.com/indices/pakistan-indices?include-major-indices=true&include-additional-indices=true&include-primary-sectors=true`
* **Karachi 100 (KSE-100):** `https://www.investing.com/indices/karachi-100` & `https://dps.psx.com.pk/indices/KSE100`
* **Karachi All Share (KSI):** `https://www.investing.com/indices/karachi-all-share`
* **Karachi 30 (KSE-30):** `https://www.investing.com/indices/karachi-30` & `https://dps.psx.com.pk/indices/KSE30`
* **Karachi Meezan 30 (KMI-30 Islamic):** `https://www.investing.com/indices/karachi-meezan-30` & `https://dps.psx.com.pk/indices/KMI30`
* **KMI All Shares Islamic Index (KMIAS):** `https://www.investing.com/indices/kmi-all-shares`
* **PSX Dividend 20 (PSXDIV20):** `https://dps.psx.com.pk/indices/PSXDIV20`

### 2.2 Dynamic Company Discovery & Risk Classification
Instead of relying on a static list of companies, the system must dynamically fetch active stocks from the PSX Data Portal and classify each stock into three actionable risk tiers based on live historical volatility and index membership:
1. **Safe Saving Companies (Low Risk):** Dividend-paying blue-chip companies (`PSXDIV20` / `KSE-30`) with low daily price volatility, suitable for steady income.
2. **Medium / Neutral Companies (50% Risk / 50% Safe):** Established `KSE-100` companies with moderate daily price swings and balanced growth/dividend potential.
3. **High-Risk Companies (Huge Profit or Huge Loss):** High-volatility momentum/turnaround stocks capable of sharp short-term gains or steep losses.
4. **Shariah Compliance Tagging:** Automatically cross-reference against `KMI-30` to label every stock as **Islamic (Shariah-Compliant)** or **Conventional**.

### 2.3 Technical Indicator Extraction & Calculation (Zero LLM)
For every discovered or purchased company, the system must extract/compute deterministic technical indicators (matching Investing.com's `-technical` methodology, e.g., `https://www.investing.com/equities/oil---gas-dev-technical`):
* **Indicators Evaluated:**
  * `RSI (14)` (Relative Strength Index)
  * `MACD (12, 26)` (Moving Average Convergence Divergence)
  * Moving Averages (`MA5`, `MA10`, `MA20`, `MA50`, `MA100`, `MA200`) Buy vs. Sell tally
* **Anti-Blocking & Reliability:** Use stealth browser headers/TLS impersonation for Investing.com URLs and automatically fall back to the official PSX End-Of-Day timeseries API (`https://dps.psx.com.pk/timeseries/eod/<SYMBOL>`) so HTTP `429` rate limits never interrupt monitoring.
* **Final Decision Output:** Map every stock clearly to one of five states: **`STRONG BUY`**, **`BUY`**, **`NEUTRAL`**, **`SELL`**, or **`STRONG SELL`**.

---

## 3. Functional User Workflow

### Step 1: Curated Opportunity Discovery ("Where to Spend")
* Display dynamically discovered companies grouped into the **3 Risk Tiers** (*Safe Saving*, *Medium / 50-50*, *High Risk*).
* Allow filtering by **Islamic (KMI-30) Only**.
* Show live **Price (PKR)**, **Volatility %**, **Technical Verdict**, **RSI(14)**, **MACD**, and **Moving Averages Tally**, with a one-click **Buy** button.

### Step 2: Investor Profiles & Mock Purchasing
* **Profile Management:** Users can create multiple virtual testing profiles with custom names (e.g., `"sub aggressive"`), set an initial virtual budget in PKR, toggle Shariah-only restrictions, **Pause/Resume** individual profiles, or **Reset** a profile back to its starting capital.
* **Mock Purchasing Desk:** Users can manually select 5–6 (or more) stocks and execute mock `BUY` or `SELL` orders at live market prices.

### Step 3: Three Portfolio Control Modes
1. **Autopilot Mode (Automated Technical Agent):**
   * Runs automatically in the background on a user-configurable schedule (e.g., every **6 minutes**, **30 minutes**, **60 minutes**, or **4 hours**).
   * Reviews technical indicators for watched and held stocks and automatically buys (`STRONG BUY`) or exits (`STRONG SELL`) within configured capital allocation limits.
2. **Risk Guardrails (Maximum Profit & Maximum Loss):**
   * User defines **Maximum Profit %** (auto-sell to lock in gains) and **Maximum Loss %** (auto-sell to prevent deeper losses).
3. **Manual Mode:**
   * User can override or supplement Autopilot at any time by manually buying or selling shares from the dashboard.

---

## 4. User Interface & Dashboard Requirements
Design a clean, responsive **light-mode executive web dashboard** featuring:

### 4.1 Top Executive Scorecard (4 Key Metrics)
Always visible at the top of the screen for the active profile:
1. **Total Invested:** Total PKR currently allocated inside active stock holdings.
2. **Available Mock Cash:** Unspent PKR balance remaining in the profile.
3. **Total Profit:** Combined unrealized profit across winning positions (in PKR and `%`).
4. **Total Loss:** Combined unrealized loss across losing positions (in PKR and `%`).

### 4.2 Navigation Tabs
1. **Opportunities ("Where to Spend"):** Filterable 3-tier stock tables with live prices, technical verdicts, and direct links to Investing.com.
2. **Profiles & Mock Purchasing:** Create/pause/reset profiles, place manual mock `BUY`/`SELL` orders, and add custom company URLs.
3. **Portfolio Monitor & Trade History:** Live holdings table showing per-stock P&L, current technical verdict, quick sell buttons, and a complete audit log of Manual vs. Autopilot trades.
4. **Autopilot & WAHA Settings:** Configure check intervals (`6m` / `30m` / `60m`), Max Profit %, Max Loss %, max allocation per stock %, PSX market-hours filter, and WAHA WhatsApp connection details.

---

## 5. WhatsApp Notifications via WAHA
Integrate with a self-hosted **WAHA (WhatsApp HTTP API)** server (`POST /api/sendText`) using configurable **WAHA URL**, **Session Name**, optional **API Key**, and **Target WhatsApp Number**.

### 5.1 Required Message Contents
Triggered on each Autopilot cycle, on a scheduled long-term review (e.g., **every 6 months / 180 days**), or manually via a **"Send to WhatsApp Now"** button:
* **Profile Summary:** Profile name, Total Invested (PKR), Current Portfolio Value (PKR), Net Profit/Loss (PKR & `%`), and Available Cash.
* **Purchased Companies Breakdown:** Complete list of every stock currently held in the profile, showing its current price, individual profit/loss, technical indicators (`RSI`, `Moving Averages`), and clear verdict (**`STRONG BUY`**, **`BUY`**, **`NEUTRAL`**, **`SELL`**, or **`STRONG SELL`**).

---

## 6. CLI & Deployment Requirements
* **Self-Contained CLI (`psx_cli.py`):** Support command-line discovery (`python psx_cli.py discover`), single-command syntax verification, and direct SQLite database synchronization (`psx_autopilot.db`).
* **Local Stack:** Python 3, Flask, SQLite, APScheduler, BeautifulSoup4, and `requests` / `curl_cffi`—requiring zero external paid APIs or local LLMs.