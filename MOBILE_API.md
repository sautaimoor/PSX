# Mobile app API (read-only, v1)

Base address: the same address you open the dashboard on, plus `/api/m/v1`, for example
`http://192.168.10.4:8501/api/m/v1` at home. Away from home use HTTPS or a VPN (see "Security").

## Get a token
Dashboard > **Autopilot & WAHA Settings** > **Mobile app access** > enter a name > **Create token**.
The token (`psx_...`) is shown once. Revoke it from the same table at any time. Keep it in the phone's secure storage
(Android Keystore / iOS Keychain), not in the code.

Send it on every request:

    Authorization: Bearer psx_xxxxxxxxxxxxxxxxxxxxxxxx

A token can only **read**. Any POST/PUT/DELETE returns 405, and it cannot reach the dashboard's own endpoints.
After 10 wrong tokens from one address, that address is locked for 15 minutes (HTTP 429).

## Endpoints (all GET, JSON)
| Path | What it returns |
|---|---|
| `/ping` | `{ok, api, time}`. Use it to test the token and the address |
| `/profiles` | List of profiles: id, name, equity, cash, invested, overall_pl, overall_pl_pct, positions, paused, autopilot_on, auto_buy, auto_sell |
| `/profiles/{id}/dashboard` | `scorecard` (invested, cash, profit, loss, equity, realised, fees...), `status` (headline, market_open, switches, last/next check), `indices` (KSE-100 etc.) |
| `/profiles/{id}/holdings` | Each holding: symbol, name, shares, avg_cost, price, value, pl, pl_pct, change_pct, verdict, rsi, weight_pct, manual_lock |
| `/profiles/{id}/trades?limit=50` | Newest first: id, ts, symbol, side, shares, price, fee, realized, source (MANUAL / AUTOPILOT / GUARDRAIL), reason |
| `/profiles/{id}/ledger?filter=all\|trades\|fees\|cash&limit=100&before={id}` | Money ledger lines with running balance; `next_before` for the next page |
| `/notifications?profile_id={id}&after={cursor}&limit=30` | Alert feed (below) |

Errors: `401` bad/revoked token, `429` locked out, `400` bad input (`{"error": "..."}`).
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

## Security
- Over plain `http://` on a public address, anyone on the path can read the token and your data. For use outside the
  home network put the app behind HTTPS (a reverse proxy with a certificate, or a tunnel) or use a VPN such as
  Tailscale. Set `PSX_HTTPS=1` when serving behind HTTPS.
- The token gives read access to all profiles. Create one per device and revoke lost phones at once.
- Data is simulated money, but holdings and strategy are still private.
