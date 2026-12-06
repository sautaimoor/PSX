# Mobile app API (v1)

The dashboard has a **Mobile API** page with the same information, live examples and a downloadable OpenAPI file
(`/api/mobile/openapi.json`, also served to apps at `/api/m/v1/openapi.json`).

Base address: the same address you open the dashboard on, plus `/api/m/v1`, for example
`http://192.168.10.4:8501/api/m/v1` at home. Away from home use HTTPS or a VPN (see "Security").

## Get a token
Dashboard > **Mobile API** > enter a name > choose **View only** or **View and trade** > **Create token**.
The token (`psx_...`) is shown once. Revoke it from the same table at any time. Keep it in the phone's secure storage
(Android Keystore / iOS Keychain), not in the code.

Send it on every request:

    Authorization: Bearer psx_xxxxxxxxxxxxxxxxxxxxxxxx

- **View only** token: reads everything below. Orders are refused with 403.
- **View and trade** token: also places simulated BUY and SELL orders (`POST .../orders`). Nothing else: it cannot change
  settings, create tokens or reach the dashboard's own endpoints. Create one per device.
After 10 wrong tokens from one address, that address is locked for 15 minutes (HTTP 429).

## Endpoints (JSON)
| Path | What it returns |
|---|---|
| `GET /health` | `{ok, api, time}`. **No token needed**, returns no data. Use it first: if it answers but `/ping` says 401, the address is right and the token is missing or wrong |
| `GET /ping` | `{ok, api, time, scope, token_name}`. Use it to test the token and the address |
| `GET /profiles/{id}` | One profile in detail: cash, limits, autopilot and auto-buy settings (read only) |
| `GET /stocks?q=&limit=&offset=` | Search by symbol or name: symbol, name, sector, price, change_pct, volume, risk_tier, shariah. `limit` (max 100) with `offset` pages through all stocks; `total` is the count |
| `GET /stocks/{symbol}` | One stock: price, risk tier, latest verdict, RSI, MACD |
| `GET /stocks/{symbol}/history?days=120` | Stored daily closes and volume plus indicators (SMA 20/50/200, EMA 12/26, RSI, MACD, volatility, 20-day support and resistance, 52-week range, 1/5/20/60-day returns, volume against average). Closes only: no open, high or low of past days |
| `GET /stocks/{symbol}/detail` | Price, performance, technical and fundamental sections (same as the Stock Detail page) |
| `GET /profiles/{id}/orders/preview?symbol=&side=&shares=` | Price, fee, total, cash left, `ok` and `problems`. Trades nothing |
| `POST /profiles/{id}/orders` | **Trade token.** Body `{side, symbol, shares, client_id, reason?}` (`reason` is optional, up to 200 characters, shown in the trade history). Returns `{order, cash, holding, replayed}` |
| `GET /profiles/{id}/price-orders?status=waiting\|all` | Orders waiting for a price (and with `all`, the last 60 finished): id, symbol, side, shares, price, direction, kind, `fires_when`, status, price_now, away_pct, expires, note, trade_id |
| `GET /profiles/{id}/price-orders/check?symbol=&side=&shares=&price=` | Trades nothing. With only `symbol`: today's price limits and day range. With all four: when the order would fire, estimated cost, `cautions` and `needs_confirm` |
| `POST /profiles/{id}/price-orders` | **Trade token.** Body `{side, symbol, shares, price, client_id, confirm?, reason?}`. Returns `{order, check, replayed}` |
| `DELETE /profiles/{id}/price-orders/{order_id}` | **Trade token.** Cancels one waiting order |
| `GET /profiles` | List of profiles: id, name, equity, cash, invested, overall_pl, overall_pl_pct, positions, paused, autopilot_on, auto_buy, auto_sell |
| `/profiles/{id}/dashboard` | `scorecard` (invested, cash, profit, loss, equity, realised, fees...), `status` (headline, market_open, switches, last/next check), `indices` (KSE-100 etc.) |
| `/profiles/{id}/holdings?owner=` | Each holding: symbol, name, shares, avg_cost, price, value, pl, pl_pct, change_pct, verdict, rsi, weight_pct, manual_lock, `owner` (`manual`, `auto` or `asad`). `?owner=manual` returns only the stocks managed by hand |
| `/profiles/{id}/day-range?owner=` | Per holding: PSX circuit limits for today, the day's low and high, where the price sits, and whether the profit target and loss limit can trigger today |
| `/profiles/{id}/trades?limit=50` | Newest first: id, ts, symbol, side, shares, price, fee, realized, source (MANUAL / AUTOPILOT / GUARDRAIL / ASAD), reason |
| `/profiles/{id}/realized?date=2026-12-02` | Profit actually locked in by sales that day (default today, Pakistan time) after every charge: `net_realized`, `before_charges`, `charges_on_sold`, per-sale rows with buy/sell charges, and `charge_items` (what was paid, by kind). Charges follow the PSX Schedule of Charges plus your broker commission and sales tax |
| `/profiles/{id}/performance?period=week` | One point per period (`day` last 30, `week` last 26, `month` last 24): `invested`, `market_value`, `cash`, `equity` (total value of the money), `capital` (money put in), `growth`, `change`, `realized_profit` and `realized_loss` (profit and loss taken by selling, after charges), `unrealized_*` (still open), `positions` held at the period's close and `sold_stocks`. |
| `/profiles/{id}/ledger?filter=all\|trades\|fees\|cash&limit=100&before={id}` | Money ledger lines with running balance; `next_before` for the next page |
| `/notifications?profile_id={id}&after={cursor}&limit=30` | Alert feed (below) |
| `/price-alerts` (GET, POST), `/price-alerts/{alert_id}` (DELETE) | Rise or fall alerts for this phone (below) |
| `/uploads` (GET, POST), `/uploads/{name}` (GET, DELETE) | Media files from this phone, saved in Uploads/<mobile_id>/ (below) |

## Placing an order
1. Find the stock with `/stocks?q=`.
2. Show the user `/profiles/{id}/orders/preview`: price, fee, total, cash left and any `problems`.
3. After the user confirms, `POST /profiles/{id}/orders` with a **new** `client_id` (a UUID is fine, 8-64 letters, digits, `-` or `_`).
4. If the connection drops before the answer arrives, send the **same** request with the **same** `client_id`. The saved answer is
   returned with `"replayed": true` and nothing is traded twice. If the first attempt failed with an error (for example not enough
   cash) the id can be used again.
Orders fill at the current stored price, are marked `MANUAL` (so autopilot leaves them alone unless the profile manages manual
holdings) and appear in the timeline as "Mobile order". At most 20 orders per minute per token.

## Price orders (buy or sell when the price reaches a level)
"Buy at 341.75" or "sell at 283.46": the order waits, and when the stock's price reaches the level it is placed as a normal `MANUAL` order, so Auto-buy and Asad leave the stock alone.
1. `GET .../price-orders/check?symbol=EFERT` gives today's limits (`range.circuit`, the band PSX fixes at the open) and the day's low and high so far.
2. `GET .../price-orders/check?symbol=&side=&shares=&price=` shows when it would fire (`fires_when`, `direction`: `up` fires when the price rises to the level, `down` when it falls to it), the cost, and `cautions`.
3. `POST .../price-orders` with a new `client_id`. A level **outside today's limits** can never be reached, so it is refused with a caution (`400`, the message says so) unless the body has `"confirm": true`; it is then cancelled at the close.
4. Poll the list. `status` is `pending` (waiting), `filled` (`trade_id` is set), `expired`, `cancelled` or `failed` (`note` says why, for example not enough cash when it fired).

Rules: day orders (an order made while the market is closed waits for the next trading day and expires at that day's close). Prices are checked every minute but quotes refresh every few minutes, so the fill price is the price when checked, which can be a little better or worse than the level; quotes older than 20 minutes are never used. Up to 20 waiting orders per profile. A `trade_manual` token can only set orders for stocks the profile manages by hand. A fill appears in the notifications feed and the timeline.

Errors: `401` bad/revoked token, `403` view-only token used for an order, `429` locked out, `400` bad input or a refused order (`{"error": "..."}`).
Amounts are PKR as numbers. Times are ISO-8601 in Pakistan time (+05:00).

## Notifications
The feed contains only things worth a phone alert: autopilot or guardrail trades, every buy or sell made by hand (type `notice`), items that need your decision (for
example a max-loss alert while auto-sell is off), and system problems (PSX unreachable, Investing.com limiting requests).
Routine cycles with no trades are not included.

    GET /notifications            first run: returns the latest alerts and a "cursor"
    GET /notifications?after=123  later: only alerts newer than the cursor, oldest first

Each item: `id, ts, profile_id, profile, type, level (trade | warning | price), title, body[], trades[]`.
`type` is what produced it (`autopilot`, `scan`, `alert`, `priceorder`, `pricealert` or `notice`, a buy or sell made by hand). A `pricealert` item also carries `symbol`, `price`, `direction` (`up` or `down`) and `alert_id`.
Store the returned `cursor` and send it as `after` next time, so each alert is shown once.

How the app learns about new alerts:
- **Polling** (works today): call `/notifications?after=<cursor>` every 1 to 5 minutes while the app is open, and from a
  background task (Android WorkManager / iOS Background App Refresh) otherwise, then show a local notification.
  Background timing is controlled by the phone's operating system, so alerts can be delayed by minutes.
- **True push** (instant, built): the server sends a Firebase Cloud Messaging push for every new item of this feed.
  1. Set up Firebase once (your own project): Firebase console > Project settings > Service accounts > Generate new private key.
     Save the file on the server PC as `data\firebase-service-account.json` (and `pip install cryptography`). The dashboard
     (Autopilot Settings > Notifications > Phone push) shows "ready" when it is found and has a **Send test push** button.
  2. In the app, after login and whenever the FCM token changes or another profile is chosen, call
     `POST /push/register {"fcm_token": "...", "profile_ids": [1], "name": "Asad's phone"}`. On logout call `DELETE /push/register`
     with the same `fcm_token`.
  3. The phone then gets a push for each **buy and sell of its profiles** (automatic, or by hand on the dashboard or any phone),
     autopilot and guardrail actions, and warnings. It never gets another profile's trades. Price alerts go only to the phone that set
     them; system warnings go to every phone. `profile_ids` missing or empty means all profiles.
  4. Each push has a `notification` (title like `Alpha: Sold 500 OGDC`, body with price and realised result) and `data`:
     `id` (the `/notifications` id), `type`, `level`, `profile_id`, `symbol`. Open the matching screen from `data`; use `/notifications`
     (or the profile's trades) for the full details. Use Android channel id `psx_alerts`.
  Pushes older than 3 hours are dropped, a burst of more than 5 to one phone becomes one "N more updates", and a token that Google says is
  dead is forgotten (register again when the app gets a new token). Pushes pass through Google's servers. Polling keeps working beside push.
- WhatsApp alerts through WAHA keep working in parallel.

## Price alerts (rise or fall)
A phone can ask to be told when a stock rises or falls. Alerts belong to the token, so each phone sees only its own, and any
token (even view only) may set them.

    POST   /price-alerts        {"client_id":"pa-0001","symbol":"EFERT","kind":"above","price":185}
    POST   /price-alerts        {"client_id":"pa-0002","symbol":"EFERT","kind":"fall_pct","pct":5,"repeat":true}
    GET    /price-alerts?status=active|triggered|cancelled|all
    DELETE /price-alerts/{alert_id}

`kind` is `above` (price rises to a level), `below` (falls to a level), `rise_pct` or `fall_pct` (moves by pct percent from the
price when the alert was made). An alert fires once and is finished, unless `repeat` is true: a level alert then fires again only
after the price has gone back across the level, and a percent alert measures from the price at which it last fired. The server
checks every active alert after each quote refresh, only against a fresh quote (not older than 20 minutes), and writes a
`pricealert` item into that phone's `/notifications` feed, so the app learns about it on its next poll. Optional `note` (up to
120 characters) is shown in the notification. A level that is already passed is refused. At most 50 active alerts per phone.
A retry with the same `client_id` returns the alert already made (`duplicate: true`). The alert is checked when prices refresh,
not on every trade tick, so it is as fast as the price refresh plus your polling interval.

## Uploads (pictures, video, audio)
The server keeps uploaded media in the `Uploads` folder next to the site, one sub-folder per mobile ID:
`Uploads/<mobile_id>/<date>-<time>_<random>_<name>.<ext>`.

    POST   /uploads             multipart/form-data: file (required), mobile_id, note
    GET    /uploads             this phone's files, folder, space used, limits
    GET    /uploads/{name}      download one of this phone's files
    DELETE /uploads/{name}      delete one of this phone's files

    curl -X POST -H "Authorization: Bearer psx_..." -F "file=@photo.jpg" -F "mobile_id=pixel-8-asad" \
      http://192.168.10.4:8501/api/m/v1/uploads

`mobile_id` is a name the app picks for the phone (3-64 letters, digits, dot, dash, underscore; also accepted as the
`X-Mobile-Id` header). The first upload ties it to the token: a later upload with a different ID is refused, and another token
cannot use the same ID (a new token may take it over once the old one is revoked, for example after reinstalling the app). With
no ID, `token-<token id>` is used. Accepted: jpg, png, gif, webp, heic, heif, avif, mp4, m4v, mov, 3gp, m4a, aac, webm, mkv, mp3,
wav, ogg, opus, flac. The start of the file must match its extension. Limits: 25 MB a file, 500 MB and 5,000 files per phone.
Sending identical bytes again keeps one copy and answers `duplicate: true`. File names are cleaned (no folders or odd
characters) and a phone can only reach its own files. The Uploads folder is excluded from git.

## Example

    curl -H "Authorization: Bearer psx_..." http://192.168.10.4:8501/api/m/v1/profiles
    curl -H "Authorization: Bearer psx_..." "http://192.168.10.4:8501/api/m/v1/notifications?after=0"
    curl -X POST -H "Authorization: Bearer psx_..." -H "Content-Type: application/json" \
      -d '{"side":"BUY","symbol":"EFERT","shares":100,"client_id":"7c1f2a9e-3b4d-4e5f-8a6b-9c0d1e2f3a4b"}' \
      http://192.168.10.4:8501/api/m/v1/profiles/1/orders

## Security
- Over plain `http://` on a public address, anyone on the path can read the token and your data. For use outside the
  home network put the app behind HTTPS (a reverse proxy with a certificate, or a tunnel) or use a VPN such as
  Tailscale. Set `PSX_HTTPS=1` when serving behind HTTPS.
- A **trade_agent** token ("Trade manual stocks and open new ones", for the local PSX Agent) is a trade_manual token that may also BUY a stock nobody holds; the stock then becomes a manual stock. Stocks owned by Auto-buy or Asad are still refused. Existing trade_manual tokens are unchanged.
- A **trade_manual** token ("Trade manual stocks only", made for an outside agent) is a trade token that the server restricts to stocks the profile currently holds and manages by hand. Orders for stocks owned by Auto-buy or Asad, or not held, get `400`. See PSX-Manual-Agent-Spec.md.
- A view-only token gives read access to all profiles; a trade token can also place orders on all profiles. Create one per device
  and revoke lost phones at once. Prefer view-only unless the app needs to trade.
- Data is simulated money, but holdings and strategy are still private.

**Exporting the list.** The Mobile API tab has an "All endpoints" table with buttons for CSV (opens in Excel), Markdown, JSON, a plain list (`METHOD url` per line), and the OpenAPI file for Postman or Swagger. The same exports are at `/api/mobile/endpoints.csv`, `.md`, `.json` and `.txt` (add `?base=http://192.168.10.4:8501` to choose the address) when you are signed in to the web page.
