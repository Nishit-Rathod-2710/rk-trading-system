# Gold Bot dashboard: HTTP API contract (v1)

This is the contract between the static frontend in `src/fxbot/dashboard/web/` and the FastAPI backend
(`src/fxbot/dashboard/server.py`, Phase G4). The backend implements it literally. The stdlib mock in
`scripts/dashboard_mock_server.py` implements the same contract with fake data, so the frontend can be
developed and tested without MT5.

It expands PLAN.md section 4.3. Endpoints marked **(added)** are not in the PLAN sketch but are needed by
the pages of section 4.2.

---

## 1. General rules

| Topic | Rule |
|---|---|
| Base URL | Same origin as the static files. API under `/api/`, static files at `/` (`/index.html`, `/login.html`, `/css/...`, `/js/...`), backtest reports at `/reports/<file>`. |
| Encoding | UTF-8 JSON. Requests with a body use `Content-Type: application/json` (except `POST /login`, which is a form). |
| Times | ISO 8601 in UTC with a `Z` suffix, seconds precision, for example `"2026-11-13T09:15:00Z"`. Query params `from` / `to` accept a full ISO time or a plain date `YYYY-MM-DD` (meaning 00:00 UTC that day; `to` dates are inclusive, meaning up to 23:59:59 UTC). The frontend shows times in the viewer's local time with UTC on hover. |
| Money | Floats in the account currency (`status.currency`, `"USD"` on the demo account), not rounded by the server beyond 2 decimals. Signed: negative is a loss. |
| Prices | Floats. `status.digits` (2 for XAUUSD) says how many decimals to show. |
| Percent | Every field ending in `_pct` is in percent units: `1.0` means 1 %. Fields named `win_rate` and probabilities (`probs`, `confidence`, `trend_aligned_p`) are fractions from 0 to 1. |
| R | `r_multiple`, `expectancy_r`, `avg_win_r`, `avg_loss_r` are multiples of the initial risk, signed. |
| Durations | Seconds, as numbers, in fields ending `_s`. |
| Symbol | Always `"XAUUSD"` (the logical name; the broker alias is resolved inside the bot). The API accepts `symbol=XAUUSD` where a symbol param exists and defaults to it. |
| Side | `"buy"` or `"sell"`, lower case. |
| Nulls | A field that is unknown or not applicable is `null`, never omitted, unless stated. Numbers that would be infinite (for example a profit factor with no losing trades) are `null` with a sibling flag explained per field. |
| Caching | All `/api/*` responses send `Cache-Control: no-store`. |

### 1.1 Error format

Every error response has this JSON body:

```json
{"error": "validation_error", "detail": "risk.risk_per_trade_pct needs a float, got 'abc'"}
```

- `error`: a short machine code (table below). The frontend shows `detail` (or `error` when `detail` is not a string) in a toast.
- `detail`: a human readable string, or an object with more fields for some codes (stated below).

| HTTP | `error` codes | When |
|---|---|---|
| 400 | `bad_request` | Malformed JSON, missing body, unknown query value that is not a validation issue. |
| 401 | `unauthorized` | Remote mode and no valid session cookie. The frontend redirects to `/login.html?next=<current hash>`. |
| 403 | `csrf_failed` | Missing or wrong `X-CSRF-Token` on a POST. The frontend refetches the token once and retries. |
| 403 | `forbidden`, `demo_only`, `live_locked` | Action not allowed (for example a test signal on a LIVE account). |
| 404 | `not_found` | Unknown path, ticket, approval id or signal id. |
| 409 | `conflict`, `already_handled`, `confirm_expired`, `confirm_mismatch`, `not_engaged`, `busy` | State changed: approval already answered from another channel (`detail` is an object `{"message": "...", "resolved_by": "telegram:12345", "result": "approved"}`), confirm token unknown or older than its `expires_in`, token issued for a different action or different parameters, kill switch not on, another control action still running. |
| 422 | `validation_error`, `hard_limit` | Values out of range or above a hard limit (`detail` may be an object `{"key": "...", "message": "...", "ceiling": 2.0}`). |
| 429 | `rate_limited` | Too many login attempts (`detail` is `{"message": "...", "retry_after_s": 300}`), also sent with a `Retry-After` header. |
| 500 | `internal_error` | Unexpected exception. `detail` is a short message, never a stack trace. |
| 503 | `unavailable` | The bot core is not ready (startup, MT5 gateway down for a call that needs it). |

---

## 2. Auth, sessions and CSRF

Two modes, set by `dashboard.remote` in `settings.yaml`:

- **Local mode** (`remote: false`, default, bound to 127.0.0.1): no login. All endpoints work without a cookie. The CSRF header is **still required on every POST** (it stops other websites open in the same browser from posting to `127.0.0.1:8080`).
- **Remote mode** (`remote: true`): one user, login required for everything except `/login.html`, `/login`, `/css/*`, `/js/*` assets and `GET /api/session`. An unauthenticated `GET /` or `GET /index.html` gets `303 See Other` to `/login.html`. An unauthenticated `/api/*` call gets `401 unauthorized`.

### 2.1 `POST /login` (remote mode)

Form body (`application/x-www-form-urlencoded`): `username`, `password`, optional `next` (a hash route such as `#/trades`, only `#/...` values are honoured).

- Success: `303` with `Location: /` (plus the `next` hash if given), and `Set-Cookie: goldbot_session=<signed>; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age=<dashboard.session_hours * 3600>`. `Secure` is left out only when the request came over plain HTTP from 127.0.0.1 (SSH tunnel).
- Wrong user or password: `303` to `/login.html?error=invalid`.
- Rate limited (5 failed attempts per 15 min per client IP): `303` to `/login.html?error=rate_limited`.
- In local mode: `303` to `/`.
- Audited as `login` / `login_failed` with actor `dashboard:<username>`.

### 2.2 `POST /logout`

Needs the `X-CSRF-Token` header. Clears the cookie. Response `200 {"ok": true}`. The frontend then goes to `/login.html` (remote) or reloads (local).

### 2.3 `GET /api/session` (added)

Always allowed. Tells the frontend which mode it is in.

```json
{"remote": true, "authenticated": true, "user": "afs", "expires_at": "2026-11-13T21:15:00Z", "display_name": "Gold Bot"}
```

Local mode: `{"remote": false, "authenticated": true, "user": "local", "expires_at": null, "display_name": "Gold Bot"}`.
Remote, not logged in: `{"remote": true, "authenticated": false, "user": null, "expires_at": null, "display_name": "Gold Bot"}`.

### 2.4 `GET /api/csrf`

```json
{"csrf_token": "b3f1c0e6f6a54d0e9a4a1d77c2f0d8e1"}
```

One token per session (remote) or per server start (local). The frontend fetches it once, keeps it in memory and sends it as the `X-CSRF-Token` header on **every** POST (including `/logout`). A wrong or missing header gives `403 csrf_failed`.

### 2.5 Audit actor

Every POST is written to the audit log by the control service with actor `dashboard:<user>` (`dashboard:local` in local mode) and channel `dashboard`.

---

## 3. Two-step confirm

Risky actions need a confirm token, matching Telegram's 60 s confirm. They are: `control/stop-all`, `control/reset-kill`, `control/mode`, `settings/apply` (token from `settings/preview`), `positions/{ticket}/close`, `positions/close-all`, `manual-trade`, `test-signal`.

**Step 1.** POST the action with its normal body and **no** `confirm_token`. Nothing is executed. Response `200`:

```json
{
  "confirm_required": true,
  "confirm_token": "c-7f3a9e21d4",
  "summary": "Close ALL 2 open XAUUSD positions (floating P/L +184.20 USD) and turn ON the kill switch.",
  "expires_in": 60,
  "details": {"positions": 2, "floating_pnl": 184.2},
  "double_confirm": false,
  "typed_confirm": "STOP"
}
```

- `confirm_token`: opaque string, single use, bound to the action, its parameters and the session.
- `summary`: one plain-text sentence shown in the confirm dialog.
- `expires_in`: seconds the token stays valid (60).
- `details`: action-specific object (documented per endpoint), may be `{}`.
- `double_confirm`: `true` only for `mode` -> `auto` on a LIVE account. The UI then shows a second dialog and must also send `"typed": "LIVE"` in step 2.
- `typed_confirm`: the word the UI asks the user to type before the confirm button is enabled, or `null`. It is `"STOP"` for `stop-all`, `"LIVE"` when `double_confirm` is true, otherwise `null`. The server checks `typed` in step 2 only when `double_confirm` is true; `"STOP"` is a UI-side guard.

**Step 2.** Repeat the same POST with the same body plus `"confirm_token": "<token>"`. Response `200`:

```json
{"ok": true, "message": "Stop All done: 2 closed, 0 failed. Kill switch ON.", "result": { ... }}
```

- `ok` is `false` when the action ran but did not fully succeed (for example one position failed to close); `message` explains. The HTTP status is still 200.
- Token older than `expires_in`, already used or unknown: `409 confirm_expired`. Token for another action or other parameters: `409 confirm_mismatch`.

Actions without a confirm (`pause`, `resume`, `approvals/{id}`) execute at once and return the same `{"ok", "message", "result"}` shape.

---

## 4. Shared objects

### 4.1 Status

Returned by `GET /api/status` and pushed as the SSE `status` event every 2 s.

| Field | Type | Meaning |
|---|---|---|
| `display_name` | string | `"Gold Bot"` |
| `symbol` | string | `"XAUUSD"` |
| `digits` | int | Price decimals (2) |
| `mode` | string | `auto` / `semi_auto` / `paper` |
| `account` | string | `DEMO` / `LIVE` (from `account_info().trade_mode`) |
| `account_login` | int or null | MT5 login number |
| `server` | string or null | Broker server name |
| `kill_switch` | bool | Kill switch engaged |
| `kill_reason` | string or null | Why it was engaged |
| `paused` | bool | New entries paused |
| `paused_reason` | string or null | For example `"watchdog: MT5 terminal not connected to the broker"` |
| `paused_until` | ISO time or null | Auto resume time, null = until resumed |
| `mt5_connected` | bool | `terminal_info().connected` |
| `ai_ok` | bool | Last Jev / LLM call succeeded and the monthly budget is not exhausted |
| `ai_detail` | string or null | Reason when `ai_ok` is false |
| `news_ok` | bool | Calendar loaded within its refresh window and RSS fetched |
| `news_detail` | string or null | Reason when `news_ok` is false |
| `market_open` | bool | Gold market open (not weekend, not in the daily break) |
| `heartbeat_age_s` | float | Seconds since the orchestrator main loop last ticked |
| `balance` | float | Account balance |
| `equity` | float | Account equity |
| `margin_free` | float | Free margin |
| `currency` | string | `"USD"` |
| `today_pnl` | float | Equity now minus equity at the day start |
| `today_pnl_pct` | float | Same, as % of day-start equity |
| `daily_loss_pct` | float | Loss today as % of day-start equity, 0 when in profit (always >= 0) |
| `daily_loss_limit_pct` | float | `risk.max_daily_loss_pct` |
| `total_drawdown_pct` | float | Drawdown from the equity peak, % (>= 0) |
| `total_drawdown_limit_pct` | float | `risk.max_total_drawdown_pct` |
| `open_risk_pct` | float | Sum of open risk (entry to current SL) across positions, % of equity; positions with SL at or past breakeven count 0 |
| `open_risk_cap_pct` | float | `risk.max_total_open_risk_pct` |
| `positions` | int | Open bot positions |
| `max_positions` | int | `risk.max_open_positions` (N) |
| `trades_today` | int | New trades opened today (UTC day) |
| `max_trades_per_day` | int | `risk.max_trades_per_day` |
| `bid`, `ask` | float or null | Last tick |
| `spread` | float or null | `ask - bid` in price units (USD) |
| `timeframes` | object | `{"entry": "M15", "trend": "H1"}` |
| `next_news` | object or null | `{"time": ISO, "currency": "USD", "impact": "high", "title": "CPI m/m", "minutes_to": 135, "blackout_start": ISO, "blackout_end": ISO}` |
| `blackout_active` | bool | A news blackout blocks new entries right now |
| `sentiment` | object | `{"XAU": 0.35, "USD": -0.20}`; each value -1..+1 or null when no usable score |
| `sentiment_updated_at` | ISO time or null | Time of the last sentiment run |
| `approvals` | int | Pending approval cards |
| `ai_cost_month` | float | AI spend this calendar month (UTC), USD |
| `ai_budget_month` | float or null | Monthly AI budget, USD, null if none set |
| `version` | string | Bot version string |
| `updated_at` | ISO time | When the snapshot was built |

Example:

```json
{
  "display_name": "Gold Bot", "symbol": "XAUUSD", "digits": 2, "mode": "auto", "account": "DEMO",
  "account_login": 5039416, "server": "MetaQuotes-Demo",
  "kill_switch": false, "kill_reason": null, "paused": false, "paused_reason": null, "paused_until": null,
  "mt5_connected": true, "ai_ok": true, "ai_detail": null, "news_ok": true, "news_detail": null,
  "market_open": true, "heartbeat_age_s": 1.4,
  "balance": 10000.0, "equity": 10184.2, "margin_free": 9620.5, "currency": "USD",
  "today_pnl": 142.7, "today_pnl_pct": 1.42, "daily_loss_pct": 0.0, "daily_loss_limit_pct": 3.0,
  "total_drawdown_pct": 1.8, "total_drawdown_limit_pct": 10.0,
  "open_risk_pct": 1.5, "open_risk_cap_pct": 3.0,
  "positions": 2, "max_positions": 5, "trades_today": 3, "max_trades_per_day": 5,
  "bid": 4012.35, "ask": 4012.62, "spread": 0.27, "timeframes": {"entry": "M15", "trend": "H1"},
  "next_news": {"time": "2026-11-13T13:30:00Z", "currency": "USD", "impact": "high", "title": "Core CPI m/m",
                "minutes_to": 135, "blackout_start": "2026-11-13T13:00:00Z", "blackout_end": "2026-11-13T14:00:00Z"},
  "blackout_active": false,
  "sentiment": {"XAU": 0.35, "USD": -0.2}, "sentiment_updated_at": "2026-11-13T10:00:00Z",
  "approvals": 1, "ai_cost_month": 3.41, "ai_budget_month": 20.0,
  "version": "0.9.0", "updated_at": "2026-11-13T11:15:02Z"
}
```

### 4.2 Position

| Field | Type | Meaning |
|---|---|---|
| `ticket` | int | MT5 position ticket |
| `symbol` | string | `"XAUUSD"` |
| `side` | string | `buy` / `sell` |
| `volume` | float | Lots |
| `open_price` | float | |
| `current_price` | float | Bid for buys, ask for sells |
| `sl` | float or null | null when no SL (should never happen) |
| `tp` | float or null | |
| `profit` | float | Floating P/L incl. swap, account currency |
| `swap` | float | Swap so far |
| `r_multiple` | float or null | Floating P/L / initial risk |
| `opened_at` | ISO time | |
| `age_s` | float | Seconds since open |
| `risk_pct` | float | Current open risk (entry to current SL) as % of equity, 0 at or past breakeven |
| `initial_risk` | float | Risk at entry, account currency |
| `breakeven` | bool | SL moved to entry or better |
| `source` | string | `auto` / `approved` / `manual` |
| `signal_id` | int or null | |

```json
{"ticket": 50123456, "symbol": "XAUUSD", "side": "buy", "volume": 0.12, "open_price": 4001.85,
 "current_price": 4012.35, "sl": 3993.4, "tp": 4018.75, "profit": 126.0, "swap": 0.0, "r_multiple": 1.24,
 "opened_at": "2026-11-13T08:45:12Z", "age_s": 8990.0, "risk_pct": 0.99, "initial_risk": 101.4,
 "breakeven": false, "source": "auto", "signal_id": 812}
```

### 4.3 Approval (pending card)

Built from `ApprovalCard` (`core/notifier.py`).

| Field | Type | Meaning |
|---|---|---|
| `id` | string | 8 hex chars |
| `symbol`, `side` | string | |
| `entry`, `sl`, `tp` | float | Estimated entry and levels |
| `lots_full` | float | Lots at full size |
| `risk_full` | float | Money at risk at full size |
| `reward_risk` | float | |
| `suggested_factor` | float | 1.0 or 0.5 (from sentiment / Jev) |
| `reasons` | string[] | Rule reasons |
| `gate_summary` | string | Jev line (`jev_text`) or `"AI unavailable (...)"` |
| `notes` | string[] | For example the sentiment line |
| `signal_id` | int | |
| `created_at`, `expires_at` | ISO time | |

### 4.4 Event (live feed item)

The same messages as Telegram, as plain text (the backend strips Telegram HTML tags and unescapes entities).

| Field | Type | Meaning |
|---|---|---|
| `id` | int | Monotonic, also used as the SSE `id:` |
| `time` | ISO time | |
| `level` | string | `info` / `warning` / `critical` |
| `kind` | string | `trade_opened`, `trade_closed`, `trade_modified`, `signal`, `signal_skipped`, `approval`, `jump`, `error`, `control`, `system`, `news` |
| `text` | string | Message text, may contain `\n` |
| `ticket` | int or null | |
| `signal_id` | int or null | |

```json
{"id": 1043, "time": "2026-11-13T11:14:58Z", "level": "info", "kind": "trade_closed",
 "text": "CLOSED XAUUSD BUY #50123401: tp, P/L +212.40 (+2.05R)", "ticket": 50123401, "signal_id": 806}
```

### 4.5 Closed trade

| Field | Type | Meaning |
|---|---|---|
| `id` | int | DB id |
| `ticket` | int | |
| `symbol`, `side` | string | |
| `volume` | float | |
| `open_price`, `close_price` | float | `close_price` = `exit_price` |
| `sl`, `tp` | float | Last known levels |
| `opened_at`, `closed_at` | ISO time | |
| `duration_s` | float | |
| `profit` | float | Net P/L incl. swap and commission (what the balance changed by) |
| `swap` | float or null | Swap part of `profit`, summed over the position's deals. `null` for trades closed before swap was recorded |
| `commission` | float or null | Commission plus fees, the other cost part of `profit` (gross price P/L = `profit - swap - commission`). `null` like `swap` |
| `r_multiple` | float or null | |
| `initial_risk` | float | |
| `exit_reason` | string | `sl`, `tp`, `manual`, `system`, `stop_out`, `breakeven`, `trailing`, `time_exit`, `supertrend`, `stop_all`, `jev_close` (Jev closed it early), `consolidation` (profit booked because price went flat), `other` |
| `source` | string | `auto` / `approved` / `manual` |
| `session` | string | Session of the open time (UTC): `asia` (22:00 to 07:00), `london` (07:00 to 13:00), `new_york` (13:00 to 22:00) |
| `signal_id` | int or null | |

---

## 5. Read endpoints

### 5.1 `GET /api/status`

Response: the Status object (4.1).

### 5.2 `GET /api/positions`

```json
{"positions": [ <Position>, ... ], "updated_at": "2026-11-13T11:15:02Z"}
```

Ordered by `opened_at` ascending.

### 5.3 `GET /api/approvals` (added)

```json
{"approvals": [ <Approval>, ... ]}
```

Pending cards only, oldest first.

### 5.4 `GET /api/events?limit=&after_id=` (added)

Recent live-feed events, newest last. `limit` default 50, max 500. `after_id` returns only events with a larger id.

```json
{"events": [ <Event>, ... ]}
```

### 5.5 `GET /api/trades?from=&to=&limit=&format=`

Closed trades with `closed_at` in `[from, to]`. Defaults: `from` = 30 days ago, `to` = now. `limit` default 500, max 5000. Newest first.

```json
{"from": "2026-10-14T00:00:00Z", "to": "2026-11-13T11:15:02Z", "count": 41, "trades": [ <Trade>, ... ]}
```

`format` = `csv`, `xlsx`, `docx` or `pdf` returns a file with `Content-Disposition: attachment; filename="goldbot-trades-<from>-<to>.<format>"`. Anything else than these, `json` or empty gives `400 bad_request`.

- `csv` (`text/csv; charset=utf-8`): a header row of the Trade field names in the order of section 4.5, then one row per trade.
- `xlsx`: a "Summary" sheet and a "Trades" sheet with every Trade field.
- `docx`, `pdf`: the summary and the columns of the Closed trades table, for reading. Times are UTC.
- `503 unavailable` when the document package is not installed on the machine (`detail` says how to fix it).

### 5.6 `GET /api/stats?period=&from=&to=`

`period`: `today`, `week` (since Monday 00:00 UTC), `month` (since the 1st, 00:00 UTC), `all`, or `custom` (needs `from` and `to`). Default `month`. Same period starts as Telegram `/pnl`.

```json
{
  "period": "month", "from": "2026-11-01T00:00:00Z", "to": "2026-11-13T11:15:02Z",
  "trades": 24, "wins": 11, "losses": 13, "win_rate": 0.458,
  "net_profit": 812.4, "gross_profit": 2940.1, "gross_loss": -2127.7,
  "profit_factor": 1.38, "profit_factor_infinite": false,
  "expectancy_r": 0.21, "avg_win_r": 1.82, "avg_loss_r": -0.98,
  "best_trade": 402.1, "worst_trade": -151.0,
  "avg_duration_s": 21240.0, "max_consecutive_losses": 4,
  "max_drawdown_pct": 3.9, "return_pct": 8.12,
  "ai_cost": 3.41, "swap": -38.2, "commission": 0.0,
  "by_session": [
    {"key": "london", "trades": 10, "wins": 5, "win_rate": 0.5, "net_profit": 501.2, "expectancy_r": 0.31,
     "profit_factor": 1.6, "profit_factor_infinite": false}
  ],
  "by_direction": [ {"key": "buy", ...}, {"key": "sell", ...} ],
  "by_exit_reason": [ {"key": "tp", ...}, {"key": "sl", ...} ]
}
```

- With no trades: counts are 0 and every ratio is `null`.
- `profit_factor` is `null` with `profit_factor_infinite: true` when there are wins and no losses.
- `max_drawdown_pct` is computed from the equity snapshots in the period (same formula as `backtest/metrics.drawdown_stats`).
- Breakdown rows use the same field names as the totals; `key` is the group value.
- `swap` and `commission` (totals and breakdown rows) are the sums of the trades' `swap` and `commission`, already inside `net_profit`; trades with `null` count 0.

### 5.7 `GET /api/equity?from=&to=&max_points=`

Equity snapshots (`equity_snapshots` table). Defaults: last 30 days. `max_points` default 1000; the server downsamples evenly (always keeping the first, last and every `day_start` row).

```json
{
  "from": "2026-10-14T00:00:00Z", "to": "2026-11-13T11:15:02Z", "currency": "USD",
  "initial_balance": 10000.0,
  "points": [{"time": "2026-10-14T00:00:00Z", "balance": 10000.0, "equity": 10000.0, "kind": "day_start"}]
}
```

`kind`: `periodic`, `day_start` or `initial`.

### 5.8 `GET /api/signals?limit=&outcome=&direction=&from=&to=`

Candidates from the `signals` table joined with their Jev verdict (`ai_verdicts`, kind `jev_gate`). `limit` default 100, max 1000. `outcome`: one of `traded`, `skipped`, `pending`, `paper`, `failed` or omitted for all. `direction`: `buy` / `sell`. Newest first.

```json
{"signals": [
  {
    "id": 812, "created_at": "2026-11-13T08:45:03Z", "bar_time": "2026-11-13T08:30:00Z",
    "symbol": "XAUUSD", "timeframe": "M15", "direction": "buy",
    "entry": 4001.9, "sl": 3993.4, "tp": 4018.75, "reward_risk": 1.98, "rule_score": 0.74,
    "reasons": ["H1 trend up: EMA21 > EMA50 > EMA200", "Pullback into 50 to 61.8% zone", "Bullish engulfing"],
    "checks": {"trend": true, "fib_zone": true, "trigger": true, "volume": false},
    "verification": {"passed": true, "failures": []},
    "sentiment": {"text": "XAU +0.35 supports buy", "factor": 1.0, "XAU": 0.35, "USD": -0.2},
    "jev": {
      "decision": "take", "action": "full",
      "probs": {"take": 0.62, "take_half": 0.27, "skip": 0.11},
      "confidence": 0.71, "confidence10": 7.1, "news_risk": "low", "trend_aligned_p": 0.83,
      "reason": "take", "text": "Jev: take (take 62%, take_half 27%, skip 11%), confidence 7.1/10, news risk low, trend aligned 83%",
      "ok": true, "error": null, "model": "jev-gate-v3", "latency_ms": 1840, "cost_usd": 0.0042
    },
    "outcome": "traded", "outcome_reason": "order filled #50123456",
    "factor": 1.0, "lots": 0.12, "risk_amount": 101.4, "ticket": 50123456, "approval_id": null,
    "leg_id": "XAUUSD-M15-20261113T0600-up"
  }
]}
```

- `checks` is the rule engine's `checks` dict as stored (keys vary with the rule set).
- `verification.failures` is the list joined into `outcome_reason` when verification failed.
- `sentiment` and `jev` are `null` when the pipeline stopped before that step. `jev.ok` is false with `error` set on an AI outage. `jev.action` is `full`, `half` or `skip`.
- `ticket` is set when `outcome` is `traded`; `approval_id` while `pending`.

### 5.9 `GET /api/bars?tf=&n=&symbol=`

Candles plus overlays for the chart page. `tf`: `M5`, `M15`, `M30`, `H1`, `H4`, `D1` (default: the entry timeframe). `n`: number of closed bars plus the forming one, default 300, max 1500. Anything else: `422 validation_error`.

```json
{
  "symbol": "XAUUSD", "tf": "M15", "digits": 2,
  "timeframes": {"entry": "M15", "trend": "H1"},
  "candles": [{"time": "2026-11-13T11:00:00Z", "open": 4010.1, "high": 4013.4, "low": 4008.9, "close": 4012.35, "volume": 1834}],
  "ema": {
    "9":   [{"time": "2026-11-13T11:00:00Z", "value": 4006.2}],
    "36":  [{"time": "2026-11-13T11:00:00Z", "value": 4001.7}],
    "200": [{"time": "2026-11-13T11:00:00Z", "value": 3988.4}]
  },
  "fib": {
    "leg_id": "XAUUSD-M15-20261113T0600-up", "direction": "up",
    "start": {"time": "2026-11-13T06:00:00Z", "price": 3984.2},
    "end":   {"time": "2026-11-13T08:15:00Z", "price": 4016.8},
    "levels": [{"ratio": 0.0, "price": 4016.8}, {"ratio": 0.382, "price": 4004.35}, {"ratio": 0.5, "price": 4000.5},
               {"ratio": 0.618, "price": 3996.65}, {"ratio": 0.786, "price": 3991.18}, {"ratio": 1.0, "price": 3984.2}],
    "zone": {"from_ratio": 0.5, "to_ratio": 0.618, "low": 3996.65, "high": 4000.5}
  },
  "sr_levels": [{"price": 4020.0, "kind": "resistance", "strength": 3}, {"price": 3985.0, "kind": "support", "strength": 2}],
  "trendlines": [{"kind": "support", "from": {"time": "2026-11-12T14:00:00Z", "price": 3975.0}, "to": {"time": "2026-11-13T10:00:00Z", "price": 4003.0}}],
  "markers": [{"time": "2026-11-13T08:45:00Z", "ticket": 50123456, "kind": "entry", "side": "buy", "price": 4001.85, "text": "BUY 0.12"},
              {"time": "2026-11-13T10:30:00Z", "ticket": 50123401, "kind": "exit", "side": "buy", "price": 4019.9, "text": "TP +212.40"}],
  "news": [{"time": "2026-11-13T13:30:00Z", "currency": "USD", "impact": "high", "title": "Core CPI m/m"}]
}
```

- Candle and overlay `time` is the bar **open** time in UTC. The last candle may be still forming.
- `ema.*` arrays have one point per candle once the EMA is warmed up (earlier bars are left out).
- `fib` is the current leg the rule engine is watching, or `null`.
- `markers`: entries and exits of bot trades whose time falls inside the candle range, snapped to the bar open time.
- `news`: USD high-impact events from the first candle time to 48 h after the last one (the chart shows future ones in a list under the chart and past ones as markers).
- Open positions are not repeated here; the chart page takes them from `/api/positions` and the SSE `position` events.

### 5.10 `GET /api/news`

```json
{
  "now": "2026-11-13T11:15:02Z",
  "blackout": {"active": false, "until": null, "event": null},
  "blackout_rules": {"currencies": ["USD"], "high_minutes_before": 30, "high_minutes_after": 30,
                     "always_avoid": ["FOMC", "Interest Rate", "Non-Farm", "CPI", "PCE", "GDP", "Fed Chair", "Powell"]},
  "events": [
    {"time": "2026-11-13T13:30:00Z", "currency": "USD", "impact": "high", "title": "Core CPI m/m",
     "forecast": "0.3%", "previous": "0.2%", "actual": null,
     "blackout_start": "2026-11-13T13:00:00Z", "blackout_end": "2026-11-13T14:00:00Z", "blocks_trading": true}
  ],
  "sentiment": {
    "XAU": {"score": 0.35, "confidence": 0.7, "drivers": ["Fed cut bets rise", "Central bank buying", "Real yields lower"],
            "updated_at": "2026-11-13T10:00:00Z", "stale": false},
    "USD": {"score": -0.2, "confidence": 0.6, "drivers": ["Soft retail sales"], "updated_at": "2026-11-13T10:00:00Z", "stale": false}
  },
  "headlines": [
    {"published_at": "2026-11-13T10:52:00Z", "source": "Kitco", "title": "Gold holds near 4,010 ahead of US CPI",
     "link": "https://www.kitco.com/...", "currencies": ["XAU", "USD"]}
  ]
}
```

- `events`: from 24 h ago to 7 days ahead, `impact` `high` / `medium` / `low`; the page shows high-impact USD events by default with a filter for the rest. `blocks_trading` is true when the event creates a blackout for XAUUSD.
- `blackout.event` is the blocking event object (same shape as in `events`) when `active`.
- `sentiment.<code>` is `null` when there is no score; `stale` is true when older than the sentiment max age.
- `headlines`: newest 50.

### 5.11 `GET /api/settings`

```json
{
  "mode": "auto", "modes": ["auto", "semi_auto", "paper"], "account": "DEMO",
  "kill_switch": false, "kill_reason": null,
  "items": [
    {"key": "risk.risk_per_trade_pct", "label": "Risk per trade", "group": "Risk", "type": "float",
     "value": 1.0, "default": 1.0, "min": 0.01, "max": null, "ceiling": 2.0, "floor": null, "step": 0.05,
     "unit": "%", "choices": null, "overridden": false,
     "description": "Money risked per full-size trade, % of equity."},
    {"key": "ai.on_outage", "label": "When the AI is down", "group": "AI", "type": "choice",
     "value": "approval", "default": "approval", "min": null, "max": null, "ceiling": null, "floor": null, "step": null,
     "unit": null, "choices": ["approval", "skip"], "overridden": false,
     "description": "approval: send an approval card. skip: drop the signal."}
  ],
  "manual": {"default_risk_pct": 1.0, "max_risk_pct": 2.0, "min_lots": 0.01, "max_lots": 5.0, "lot_step": 0.01},
  "test_signal_allowed": true
}
```

- `items` are exactly the control service's `SETTABLE` keys (PLAN 5.3): `risk.risk_per_trade_pct`, `risk.max_daily_loss_pct`, `risk.max_total_drawdown_pct`, `risk.max_trades_per_day`, `risk.max_open_positions`, `risk.max_positions_per_symbol`, `risk.max_total_open_risk_pct`, `risk.min_entry_spacing_atr`, `risk.max_spread_atr`, `risk.min_reward_risk`, `strategy.min_rule_score`, `ai.on_outage`, `ai.confidence.skip_below`, `ai.confidence.half_size_below`, `news.blackout.high_minutes_before`, `news.blackout.high_minutes_after`, `news.sentiment.strong`, `news.sentiment.moderate`, `trade_management.breakeven_at_r`, `trade_management.max_trade_duration_hours`, `telegram.approval_timeout_minutes`.
- `type`: `int`, `float` or `choice`. `min` / `max` are the pydantic field constraints, `ceiling` / `floor` the `hard_limits.yaml` limits (only a hand edit can change them). Any may be `null`.
- `overridden`: the value comes from runtime overrides, not `settings.yaml`.
- `test_signal_allowed` is false on a LIVE account.

### 5.12 `GET /api/audit?limit=&before_id=&channel=&action=`

`limit` default 100, max 500. `before_id` for paging back. `channel`: `dashboard`, `telegram`, `mt5_panel`, `system`. Newest first.

```json
{"entries": [
  {"id": 3310, "created_at": "2026-11-13T11:02:10Z", "actor": "dashboard:local", "channel": "dashboard",
   "action": "set_setting", "detail": {"key": "risk.risk_per_trade_pct", "old": 1.0, "new": 0.75}}
], "has_more": true}
```

`channel` is derived from the actor prefix (`telegram:<chat_id>` -> `telegram`, `mt5_panel` -> `mt5_panel`, `dashboard:<user>` -> `dashboard`, anything else -> `system`).

### 5.13 `GET /api/health`

```json
{
  "ok": true, "version": "0.9.0", "started_at": "2026-11-13T06:00:01Z", "uptime_s": 18901.0,
  "checks": [
    {"name": "mt5", "ok": true, "detail": "connected, last tick 0.8 s ago", "checked_at": "2026-11-13T11:15:00Z"},
    {"name": "database", "ok": true, "detail": "fxbot.db 14.2 MB", "checked_at": "2026-11-13T11:15:00Z"},
    {"name": "jev", "ok": true, "detail": "last call 08:45 UTC, 1.8 s", "checked_at": "2026-11-13T11:15:00Z"},
    {"name": "news_calendar", "ok": true, "detail": "84 events, refreshed 10:00 UTC", "checked_at": "2026-11-13T11:15:00Z"},
    {"name": "rss", "ok": true, "detail": "6 of 6 feeds ok", "checked_at": "2026-11-13T11:15:00Z"},
    {"name": "telegram", "ok": true, "detail": "polling", "checked_at": "2026-11-13T11:15:00Z"},
    {"name": "panel_file", "ok": true, "detail": "written 2 s ago", "checked_at": "2026-11-13T11:15:00Z"}
  ],
  "loops": [
    {"name": "bars", "ok": true, "interval_s": 5, "last_run_at": "2026-11-13T11:15:00Z",
     "errors_24h": 0, "last_error": null, "last_error_at": null}
  ],
  "recent_errors": [{"time": "2026-11-13T07:12:44Z", "source": "news", "message": "RSS feed timeout: fxstreet"}]
}
```

Loop names follow the orchestrator tasks (`bars`, `kill`, `sync`, `equity`, `jump`, `health`, `news`, `sentiment`, `panel`, `web`).

### 5.14 `GET /api/ai-cost`

```json
{
  "month": "2026-11", "total_usd": 3.41, "budget_usd": 20.0, "pct_of_budget": 17.05,
  "calls": 412, "errors": 3,
  "by_kind": [{"kind": "jev_gate", "calls": 58, "errors": 1, "cost_usd": 0.24},
              {"kind": "sentiment", "calls": 354, "errors": 2, "cost_usd": 3.17}],
  "by_day": [{"date": "2026-11-01", "calls": 31, "cost_usd": 0.26}]
}
```

`budget_usd` and `pct_of_budget` are `null` when no budget is configured.

### 5.15 `GET /api/logs?n=` (added)

Tail of the bot log file. `n` default 200, max 2000.

```json
{"file": "logs/fxbot.log", "lines": ["2026-11-13 11:15:00 INFO fxbot.core.orchestrator bar close XAUUSD M15"]}
```

Secrets are never logged, so lines are returned as they are.

### 5.16 `GET /api/reports` (added)

Backtest HTML reports in `reports/`, newest first. Files are served read-only at `/reports/<name>` (same auth as the dashboard).

```json
{"reports": [{"name": "gold_h1_h4_oos.html", "url": "/reports/gold_h1_h4_oos.html", "modified_at": "2026-11-12T18:40:00Z", "size_bytes": 482113}]}
```

### 5.17 `GET /api/report/monthly?month=YYYY-MM` (added)

The monthly report (PLAN G9), the same data as Telegram `/report month`. `month` defaults to the current month; a malformed value gives `422 validation_error`. A month is a calendar month in **broker server time** (same convention as `/api/stats` and Telegram `/pnl`), so `from` is server midnight on the 1st converted to UTC. For the current month `to` is now and `complete` is false.

```json
{
  "month": "2026-10", "from": "2026-09-30T21:00:00Z", "to": "2026-10-31T21:00:00Z", "complete": true,
  "generated_at": "2026-11-01T16:30:00Z",
  "trades": 24, "wins": 11, "losses": 13, "win_rate": 0.458,
  "net_profit": 812.4, "gross_profit": 2940.1, "gross_loss": -2127.7, "swap": -38.2, "commission": 0.0,
  "profit_factor": 1.38, "profit_factor_infinite": false, "expectancy_r": 0.21,
  "best_trade": {"ticket": 50123401, "symbol": "XAUUSD", "side": "buy", "volume": 0.12, "profit": 402.1,
                 "r_multiple": 3.9, "closed_at": "2026-10-14T15:02:00Z", "exit_reason": "tp"},
  "worst_trade": {"ticket": 50123433, "symbol": "XAUUSD", "side": "sell", "volume": 0.1, "profit": -151.0,
                  "r_multiple": -1.48, "closed_at": "2026-10-21T13:31:00Z", "exit_reason": "sl"},
  "max_drawdown_pct": 3.9, "start_equity": 10000.0, "end_equity": 10812.4, "return_pct": 8.124,
  "signals": {"evaluated": 230, "traded": 24, "skipped": 201, "paper": 0, "pending": 0, "failed": 5,
              "skip_reasons": [{"reason": "price not in the Fibonacci zone", "count": 90},
                               {"reason": "Jev skip: Jev decision: skip", "count": 31}]},
  "jev": {"calls": 58, "full": 20, "half": 6, "skip": 31, "errors": 1},
  "ai": {"cost_usd": 3.41, "calls": 412, "budget_usd": 20.0, "pct_of_budget": 17.05},
  "events": [{"time": "2026-10-09T14:00:00Z", "kind": "daily_limit", "actor": "risk",
              "reason": "daily loss limit: daily loss 3.02% hit the 3.0% limit"}]
}
```

- Trade figures follow `/api/stats` (5.6): closed trades with `closed_at` in the month, `net_profit` is net, `swap` and `commission` are the cost parts inside it, ratios are `null` with no trades, `profit_factor` `null` plus `profit_factor_infinite: true` with wins and no losses.
- `best_trade` / `worst_trade`: highest / lowest `profit`, `null` with no trades.
- `max_drawdown_pct`, `start_equity`, `end_equity`: from the equity snapshots in the month (`null` without snapshots). `return_pct` = `net_profit / start_equity`.
- `signals`: every candidate created in the month by outcome. `skip_reasons`: the top 5 reasons of skipped ones, numbers replaced by `#` so similar reasons group; a skip with several verification failures counts once per failure.
- `jev`: Jev gate verdicts in the month by action (`full` = take, `half`, `skip`), `errors` = calls that failed (AI down).
- `ai`: AI spend and calls in the month (all kinds), against `ai.monthly_budget_usd` (`budget_usd` and `pct_of_budget` `null` when no budget is set).
- `events`: from the audit log, oldest first: `kind` `kill_switch` (engaged), `kill_switch_reset`, `daily_limit` (new entries paused by the daily loss limit).

### 5.18 `GET /api/pending` (added)

Trades the bot may open next. Read only: the bot sends market orders, so most rows are setups waiting for price, not orders at the broker. Rebuilt at most every 15 s.

```json
{
  "items": [{"kind": "waiting", "strategy": "london", "name": "London breakout", "symbol": "XAUUSD", "side": "buy",
             "timeframe": "M15", "level": 3652.4, "sl": 3634.1, "tp": 3679.85, "lots": 0.05,
             "status": "Checks pass now, waiting for price to come back to the level", "ready": true,
             "since": "2026-12-23T08:15:00Z", "expires_at": "2026-12-23T10:15:00Z", "ticket": null}],
  "blocked": null, "errors": [], "updated_at": "2026-12-23T08:31:02Z"
}
```

- `kind`: `waiting` (armed setup waiting for its retest), `scheduled` (daily minimum trade), `approval` (open approval card), `broker` (real pending order in MT5, with `ticket`).
- `level`: price the setup waits for, `null` = market price. `sl`, `tp`, `lots` are estimates at that level; `lots` is the most the risk settings allow before Jev.
- `ready`: `true` when the trend and indicator checks pass now, `false` when one blocks it (`status` says which), `null` when that does not apply.
- `blocked`: why no new trade can open at all right now (pause, kill switch, session), or `null`. `errors`: parts that could not be checked.

---

## 6. Control endpoints (POST)

Every POST needs the `X-CSRF-Token` header and is audited with actor `dashboard:<user>`. Response shapes follow section 3.

### 6.1 `POST /api/control/stop-all` (confirm)

Body: `{"reason": "optional text", "confirm_token": "..."}`. Closes every bot position and engages the kill switch (same as Telegram `/stopall` and the panel button).

Step 1 `details`: `{"positions": 2, "floating_pnl": 184.2}`, `typed_confirm: "STOP"`.
Step 2 `result`: `{"closed": [50123456, 50123470], "failed": [{"ticket": 50123471, "error": "retcode 10004 requote"}], "kill_switch": true}`.

### 6.2 `POST /api/control/reset-kill` (confirm)

Body: `{"confirm_token": "..."}`. `409 not_engaged` when the kill switch is already off.
Step 1 `details`: `{"kill_reason": "daily loss limit 3.0% reached"}`. Step 2 `result`: `{"kill_switch": false}`.

### 6.3 `POST /api/control/pause`

Body: `{"reason": "optional text", "minutes": 60}`; `minutes` null or missing = until resumed. Range 1 to 10080.
Result: `{"paused": true, "paused_reason": "dashboard: lunch", "paused_until": "2026-11-13T12:15:00Z"}`. Open trades keep being managed.

### 6.4 `POST /api/control/resume`

Body: `{}`. Result: `{"paused": false}`. If the kill switch is on, `message` says that new trades stay blocked until it is reset.

### 6.5 `POST /api/control/mode` (confirm)

Body: `{"mode": "semi_auto", "confirm_token": "...", "typed": "LIVE"}`. `mode` in `auto` / `semi_auto` / `paper`, else `422`. Same mode as now: `409 conflict`.
Step 1 `details`: `{"old": "auto", "new": "semi_auto", "account": "DEMO"}`; `double_confirm` and `typed_confirm: "LIVE"` when the new mode is `auto` and the account is LIVE. Step 2 without `"typed": "LIVE"` in that case: `422 validation_error`.
Result: `{"mode": "semi_auto"}`.

### 6.6 `POST /api/settings/preview`

Body: `{"key": "risk.risk_per_trade_pct", "value": 0.75}` (`value` may be a number or a string; it is converted with the item's type). Uses the same validation as Telegram `/set` (`validate_setting`): type, field range, hard limits.

Response `200`:

```json
{"confirm_required": true, "confirm_token": "s-91be02", "expires_in": 60,
 "summary": "Risk per trade: 1.0 % to 0.75 %",
 "details": {"key": "risk.risk_per_trade_pct", "label": "Risk per trade", "old": 1.0, "new": 0.75,
             "ceiling": 2.0, "floor": null, "unit": "%"},
 "double_confirm": false, "typed_confirm": null, "warnings": [], "risk_up": false}
```

`risk_up` (added 2026-11-16): true when the change lets the bot take more risk (see `raises_risk` in `control/settings.py`). The dashboard applies a change with `risk_up: false` straight away (autosave, toast with Undo) and shows the confirm dialog only when it is true. The token is still required either way.

`warnings`: plain strings, for example `"Above 1.5 % per trade: losses add up fast with 5 positions."`. Errors: `422 validation_error` or `422 hard_limit` with `detail` `{"key", "message", "ceiling"}`; unknown key `422 validation_error`.

### 6.7 `POST /api/settings/apply` (confirm)

Body: `{"confirm_token": "s-91be02"}`. Applies the previewed change and saves it to the runtime overrides file.
Result: `{"key": "risk.risk_per_trade_pct", "old": 1.0, "new": 0.75}`. If the value changed from another channel since the preview: `409 conflict`.

### 6.8 `POST /api/positions/{ticket}/close` (confirm)

Body: `{"confirm_token": "..."}`. Unknown ticket: `404 not_found`.
Step 1 `details`: `{"ticket": 50123456, "side": "buy", "volume": 0.12, "profit": 126.0}`.
Result: `{"ticket": 50123456, "closed": true, "close_price": 4012.3, "profit": 125.4}`.

### 6.9 `POST /api/positions/close-all` (confirm)

Body: `{"confirm_token": "..."}`. Closes every bot position; does **not** touch the kill switch (that is Stop All).
Step 1 `details`: `{"positions": 2, "floating_pnl": 184.2}`. Result: `{"closed": [..], "failed": [..]}`. No positions: `409 conflict`.

### 6.10 `POST /api/approvals/{id}`

Body: `{"action": "approve"}`, `action` in `approve` (suggested size), `half` (half size), `reject`. No confirm (the card is the confirm). First answer wins across channels: if it was already answered or expired, `409 already_handled` with `detail.resolved_by` and `detail.result`. Unknown id: `404`.
Result: `{"status": "opened", "reason": "order filled", "ticket": 50123480, "signal_id": 815}`; `status` as `Outcome.status` in `core/pipeline.py` (`opened`, `skipped`, `failed`, `paper`).

### 6.11 `POST /api/manual-trade` (confirm)

Body: `{"side": "buy", "risk_pct": 0.5}` or `{"side": "sell", "lots": 0.05}` (exactly one of `risk_pct` / `lots`), plus `confirm_token` in step 2. SL and TP are placed automatically like Telegram `/buy` and `/sell` (`manual_levels`: beyond the last swing, at least 1.5 ATR, TP at 2 R). Same limits as Telegram (kill switch, pause does **not** block manual trades, hard limits do). `risk_pct` above the hard ceiling: `422 hard_limit`.
Step 1 `details`: `{"side": "buy", "entry": 4012.62, "sl": 3998.9, "tp": 4040.06, "lots": 0.07, "risk_amount": 96.0, "risk_pct": 0.94, "reward_risk": 2.0, "mode": "auto"}`.
Result: `{"ticket": 50123490, "lots": 0.07, "entry": 4012.7}`. In `paper` mode `ticket` is null and `message` says no order was sent.

### 6.12 `POST /api/test-signal` (confirm, demo only)

Body: `{"side": "buy", "noai": false}`. LIVE account: `403 demo_only`. Same flow as Telegram `/testsignal`: a forced signal through limits, verification, news, sentiment, Jev (skipped when `noai` is true), sizing and the current mode.
Step 1 `details`: `{"side": "buy", "noai": false, "mode": "auto", "then": "a real DEMO order"}`.
Result: `{"status": "opened", "reason": "...", "signal_id": 816, "ticket": 50123491, "approval_id": null}`.

---

## 7. Live stream: `GET /api/stream` (Server-Sent Events)

`Content-Type: text/event-stream`, `Cache-Control: no-store`, `X-Accel-Buffering: no`. Same auth as the other endpoints (cookie; `EventSource` sends it automatically). Each message:

```
event: status
data: {"mode":"auto", ... }

```

`data` is always one line of JSON. Events:

| Event | When | `data` |
|---|---|---|
| `hello` | Once, right after connecting | `{"server_time": ISO, "version": "0.9.0", "remote": false, "user": "local", "last_event_id": 1043}` |
| `status` | Every 2 s | Status object (4.1) |
| `position` | On open / close, and `updated` for every open position every 2 s | `{"action": "opened" \| "updated" \| "closed", "position": <Position>}`. For `closed` the position carries its last values and the frontend removes it. |
| `approval` | Card added, answered or expired | `{"action": "added" \| "resolved" \| "expired", "approval": <Approval>, "resolved_by": "telegram:12345" or null, "result": "approved" \| "half" \| "rejected" \| null}` |
| `event` | Every live-feed message | Event object (4.4). Sent with `id: <event.id>`. |

- A comment line `: ping` is sent every 15 s so proxies keep the connection open.
- `retry: 3000` is sent once at the start.
- On reconnect the browser sends `Last-Event-ID`; the server then replays the `event` messages with a larger id (up to 200) before live data.
- The frontend treats the bot as offline when no `status` arrives for 10 s, shows the "BOT OFFLINE" banner, reconnects with back-off (1, 2, 5, 10, 15 s) and polls `GET /api/status` every 5 s until the stream works again.

---

## 8. Endpoint index

| Method | Path | Section |
|---|---|---|
| POST | `/login` | 2.1 |
| POST | `/logout` | 2.2 |
| GET | `/api/session` | 2.3 |
| GET | `/api/csrf` | 2.4 |
| GET | `/api/status` | 5.1 |
| GET | `/api/stream` | 7 |
| GET | `/api/positions` | 5.2 |
| GET | `/api/approvals` | 5.3 |
| GET | `/api/events` | 5.4 |
| GET | `/api/trades` | 5.5 |
| GET | `/api/stats` | 5.6 |
| GET | `/api/equity` | 5.7 |
| GET | `/api/signals` | 5.8 |
| GET | `/api/bars` | 5.9 |
| GET | `/api/news` | 5.10 |
| GET | `/api/settings` | 5.11 |
| GET | `/api/audit` | 5.12 |
| GET | `/api/health` | 5.13 |
| GET | `/api/ai-cost` | 5.14 |
| GET | `/api/logs` | 5.15 |
| GET | `/api/reports` | 5.16 |
| GET | `/api/report/monthly` | 5.17 |
| GET | `/reports/<file>` | 5.16 |
| POST | `/api/control/stop-all` | 6.1 |
| POST | `/api/control/reset-kill` | 6.2 |
| POST | `/api/control/pause` | 6.3 |
| POST | `/api/control/resume` | 6.4 |
| POST | `/api/control/mode` | 6.5 |
| POST | `/api/settings/preview` | 6.6 |
| POST | `/api/settings/apply` | 6.7 |
| POST | `/api/positions/{ticket}/close` | 6.8 |
| POST | `/api/positions/close-all` | 6.9 |
| POST | `/api/approvals/{id}` | 6.10 |
| POST | `/api/manual-trade` | 6.11 |
| POST | `/api/test-signal` | 6.12 |
