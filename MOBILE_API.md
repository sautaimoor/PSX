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
| `GET /ping` | `{ok, api, time, scope, token_name}`. Use it to test the token and the address |
| `GET /profiles/{id}` | One profile in detail: cash, limits, autopilot and auto-buy settings (read only) |
| `GET /stocks?q=&limit=` | Search by symbol or name: symbol, name, price, change_pct, risk_tier, shariah |
| `GET /stocks/{symbol}` | One stock: price, risk tier, latest verdict, RSI, MACD |
| `GET /stocks/{symbol}/detail` | Price, performance, technical and fundamental sections (same as the Stock Detail page) |
| `GET /profiles/{id}/orders/preview?symbol=&side=&shares=` | Price, fee, total, cash left, `ok` and `problems`. Trades nothing |
| `POST /profiles/{id}/orders` | **Trade token.** Body `{side, symbol, shares, client_id}`. Returns `{order, cash, holding, replayed}` |
| `GET /profiles` | List of profiles: id, name, equity, cash, invested, overall_pl, overall_pl_pct, positions, paused, autopilot_on, auto_buy, auto_sell |
| `/profiles/{id}/dashboard` | `scorecard` (invested, cash, profit, loss, equity, realised, fees...), `status` (headline, market_open, switches, last/next check), `indices` (KSE-100 etc.) |
| `/profiles/{id}/holdings` | Each holding: symbol, name, shares, avg_cost, price, value, pl, pl_pct, change_pct, verdict, rsi, weight_pct, manual_lock |
| `/profiles/{id}/trades?limit=50` | Newest first: id, ts, symbol, side, shares, price, fee, realized, source (MANUAL / AUTOPILOT / GUARDRAIL), reason |
| `/profiles/{id}/ledger?filter=all\|trades\|fees\|cash&limit=100&before={id}` | Money ledger lines with running balance; `next_before` for the next page |
| `/notifications?profile_id={id}&after={cursor}&limit=30` | Alert feed (below) |

## Placing an order
1. Find the stock with `/stocks?q=`.
2. Show the user `/profiles/{id}/orders/preview`: price, fee, total, cash left and any `problems`.
3. After the user confirms, `POST /profiles/{id}/orders` with a **new** `client_id` (a UUID is fine, 8-64 letters, digits, `-` or `_`).
4. If the connection drops before the answer arrives, send the **same** request with the **same** `client_id`. The saved answer is
   returned with `"replayed": true` and nothing is traded twice. If the first attempt failed with an error (for example not enough
   cash) the id can be used again.
Orders fill at the current stored price, are marked `MANUAL` (so autopilot leaves them alone unless the profile manages manual
holdings) and appear in the timeline as "Mobile order". At most 20 orders per minute per token.

Errors: `401` bad/revoked token, `403` view-only token used for an order, `429` locked out, `400` bad input or a refused order (`{"error": "..."}`).
Amounts are PKR as numbers. Times are ISO-8601 in Pakistan time (+05:00).

## Notifications
The feed contains only things worth a phone alert: autopilot or guardrail trades, items that need your decision (for
example a max-loss alert while auto-sell is off), and system problems (PSX unreachable, Investing.com limiting requests).
Routine cycles with no trades are not included.

    GET /notifications            first run: returns the latest alerts and a "cursor"
    GET /notifications?after=123  later: only alerts newer than the cursor, oldest first

Each item: `id, ts, profile_id, profile, level (trade | warning), title, body[], trades[]`.
Store the returned `cursor` and send it as `after` next time, so each alert is shown once.

How the app learns about new alerts:
- **Polling** (works today): call `/notifications?after=<cursor>` every 1 to 5 minutes while the app is open, and from a
  background task (Android WorkManager / iOS Background App Refresh) otherwise, then show a local notification.
  Background timing is controlled by the phone's operating system, so alerts can be delayed by minutes.
- **True push** (instant): needs a push service such as Firebase Cloud Messaging with a Firebase project of your own.
  The server would send one push per new alert and the app would then fetch the details. Not built yet.
- WhatsApp alerts through WAHA keep working in parallel.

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
- A view-only token gives read access to all profiles; a trade token can also place orders on all profiles. Create one per device
  and revoke lost phones at once. Prefer view-only unless the app needs to trade.
- Data is simulated money, but holdings and strategy are still private.
