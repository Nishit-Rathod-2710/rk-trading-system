# PLAN: Fully Automated Gold (XAUUSD) Trading System with Web Dashboard

Client: Allneeds Financial Services (AFS)
Built by: Dwarkadhish NeuralStack Limited
Based on: `SoW AI-Based Automated Forex Trading System v 1.0.pdf` (October 2026) and the forex build in this repo
Plan date: 13 November 2026 (replaces the 9 November forex plan, which is kept in git history at commit `5326869`)

---

## 1. Summary

The existing forex bot (MT5 gateway, indicator engine, EMA + Fibonacci rules, risk engine, backtester, news and Jev AI layer, Telegram bot, MT5 chart panel, fail-safes) is turned into a **gold-only, fully automated** trading system with a **web dashboard built in plain HTML, CSS and JavaScript**.

What changes, in one line each:

1. **Instrument**: XAUUSD only (broker symbol configurable), with gold-specific sizing, spread, margin, session and volatility handling.
2. **Strategy**: the same EMA + Fibonacci rules, retuned and re-tested **on gold only**, across three timeframe families, with pre-registered pass criteria.
3. **Automation**: `auto` becomes the default mode. `semi_auto` and `paper` stay available. Several gold positions may be open at once (configurable N).
4. **Dashboard**: a new local web app served by the bot itself: live monitoring **and** full control (Stop All, pause/resume, mode, settings, close trades, approvals).
5. **Channels**: Telegram and the MT5 chart panel **stay as they are**, next to the dashboard. All three use one shared control layer, so they always behave the same way.
6. **AI**: Jev stays the final gate. The news LLM is refocused on gold drivers. Both can still only block or shrink a trade, never open one.

### 1.1 Decisions taken (clarification round, 13 Nov 2026)

| Topic | Decision |
|---|---|
| Strategy | Keep EMA + Fibonacci, gold only. Retune and backtest on XAUUSD. |
| Timeframes | Backtest M15/H1, H1/H4 and H4/D1 on gold, choose by criteria fixed **before** running. |
| Automation | `auto` is the default. `semi_auto` (approval cards) and `paper` stay as options. |
| AI outage | Unchanged behaviour by default: approval card (Telegram and dashboard), expires if nobody answers. A config switch allows `skip` instead. |
| Positions | Up to N gold positions at once (configurable), capped by total open risk. |
| Dashboard role | Monitor plus full control. |
| Dashboard access | Localhost by default. Optional remote access on the VPS behind a password login (HTTPS via reverse proxy or SSH tunnel). |
| Telegram | Kept with all current commands. |
| MT5 panel | Kept, updated for gold. |
| AI layer | Keep Jev (final gate) and news sentiment (retuned for gold). |
| Account | **Demo (paper money) only** for now, on the current MetaQuotes-Demo account. No live broker chosen yet, so Phase G8 waits for that choice. |
| Risk | 1% risk per trade, up to **5 gold positions open** at once, at most **5 new trades per day**, total open risk capped at 3%, daily loss 3%, total drawdown 10%. |
| G2 pass criteria | Confirmed as written in Phase G2. |
| Dashboard users | One login. |
| Package name | Keep `fxbot`; only the display name changes to "Gold Bot". |
| SoW changes | Approved: gold only, web dashboard added, Telegram kept, LLM sentiment and Jev as filters, monthly AI cost. |

### 1.2 Important warning carried over from the research

Sessions 5 and 8 (see `PROGRESS.md`) showed that **EMA + Fibonacci has no edge on 9 instruments over many years**, including on a 10-year hold-out. Gold was one of the 9 and looked slightly better than average in-sample (for example +0.17R to +0.32R on 14 to 19 trades at H4/D1), but those samples are far too small to trust.

This plan therefore puts a **hard go / no-go gate** after the gold backtest (Phase G2). If the gold rules do not pass the criteria fixed in advance, the system is **not** run in `auto` on real money. The dashboard and automation work (G3 to G5) is useful whatever the strategy, so it can continue in parallel, and a different rule set can be plugged into `strategy/rules.py` later without changing anything else.

---

## 2. What stays, what changes, what is new

### 2.1 Stays as it is (already built and tested, 127 tests passing)

- MT5 gateway (single worker thread, reconnect, the `order_check` / `order_send` kwargs fix).
- Indicator engine (EMA, ATR, MACD, Supertrend, volume, swings, Fibonacci, trend lines, S/R).
- Executor (filling mode, retcodes, retries, broker-side SL/TP on every order, kill-switch check before every send).
- Sizing from `order_calc_profit` (already fixes the wrong XAUUSD `tick_value` on MetaQuotes-Demo).
- Run state, kill switch (DB plus flag file), pause, per-symbol pause.
- Database, logging, config loader, hard limits, runtime overrides.
- Backtest engine, metrics, HTML reports, Jev replay, history fetcher.
- News calendar, RSS ingestion, sentiment pipeline, Jev client and gate.
- Telegram bot, approvals, confirms and audit.
- Jump detector, watchdog, dead-man script.

### 2.2 Changes (gold adaptation)

| Area | Current (forex) | Gold version |
|---|---|---|
| Symbols | `[EURUSD, GBPUSD, USDJPY]` | `[XAUUSD]`, plus `symbol_suffix` / alias for brokers that use `XAUUSD.m`, `GOLD`, etc. Code stays multi-symbol capable. |
| Spread limit | `max_spread_points: 20` (fixed points, hard ceiling 50) | Spread limit as a **fraction of ATR** (for example at most 0.15 ATR) plus an absolute ceiling in price (for example 0.60 USD). Gold spreads are 15 to 50 points and widen around news and the daily break. |
| Position limits | One position per symbol, max positions per currency | `max_positions_per_symbol` (N), **total open risk cap** (% of equity across all gold trades), minimum spacing between entries (ATR or bars), same-direction-only switch. Per-currency exposure is not needed for one instrument and is switched off. |
| Margin | Not checked separately | `order_calc_margin` before each order. Refuse if free margin after the trade would fall below a configured % (gold leverage is often lower than forex). |
| Sessions | Forex rollover 23:45 to 00:30 server, Friday 20:00 cutoff | Gold daily break (broker-specific, typically 1 hour around the server day change), Friday early close, optional entry window (London and New York hours). Read the actual hours from the broker in G0. |
| SL / TP sizing | `min_sl_atr`, `sl_atr_buffer` tuned on forex | Retuned on gold in G2. Add an optional minimum SL in price (USD) so a quiet ATR cannot give a stop inside the spread noise. |
| Jump detector | 3x ATR in 60 s | Same logic, threshold retuned on gold tick data (gold spikes are larger and more frequent around US data). |
| News calendar | Blackout by the two currencies in the pair name | `XAUUSD` maps to `XAU` and `USD` already. ForexFactory does not list XAU events, so the blackout effectively follows **USD high-impact events** plus a gold keyword list (FOMC, CPI, PCE, NFP, Fed Chair, rate decision). Optional: also avoid high-impact CNY events. |
| News sentiment | LLM scores 9 currencies, pair score = base minus quote | LLM prompt rewritten for gold: scores XAU directly using gold drivers (Fed path, real yields, USD, risk-off / geopolitics, central bank buying, ETF flows). USD score still used as a second input. RSS feed list extended with gold-focused feeds (verified in G0). |
| Jev snapshot | Generic forex fields | Add gold context: session (Asia / London / NY), distance to the daily open, ATR regime vs 20-day average, minutes to the next USD high-impact event, XAU and USD sentiment separately. |
| Backtest costs | Spread floor 20 points for gold, no swap | Keep the floor, add **swap** (long and short swap per lot per night from the symbol spec, triple swap day) because H4/D1 gold trades hold for days. |
| Defaults | `mode: semi_auto` | `mode: auto` (still demo-only until the live guard is unlocked by hand). |
| Name in messages | "fxbot" | Display name configurable (for example "Gold Bot"). The Python package name `fxbot` is kept to avoid churn (see open question 6). |

### 2.3 New

1. **Control service** (`src/fxbot/control/`): one place for every action (stop all, reset kill switch, pause, resume, set mode, change a setting, close a trade, approve / reject, manual trade, test signal). Telegram, the dashboard and the MT5 panel all call it. Validation against hard limits, confirms and the audit log live here, not in each channel.
2. **Status snapshot** (`src/fxbot/core/snapshot_service.py`): one in-memory snapshot built every 2 to 3 s (account, positions, limits usage, last signals, news, sentiment, health, AI cost). The MT5 panel file, Telegram `/status` and the dashboard all read from it, so the numbers always match.
3. **Event bus** (`src/fxbot/core/events.py`): every notifier message (trade opened, closed, modified, skipped, jump, error, approval) is published once and fanned out to Telegram, the dashboard live feed and the log.
4. **Web dashboard**: FastAPI backend inside the bot process plus a static HTML/CSS/JS frontend (section 4).
5. **Multi-position trade management** for N gold positions (per-ticket breakeven, trailing, time exit, Supertrend exit; reconciliation per ticket).

---

## 3. Architecture

```
                         +----------------------+      +-----------------------+
                         |  Web dashboard (JS)  |      |  Telegram bot (you)   |
                         |  browser, HTML/CSS   |      |  alerts and commands  |
                         +----------+-----------+      +-----------+-----------+
                          REST + SSE|                              |
                         +----------v-----------+                  |
                         |  FastAPI (uvicorn),  |                  |
                         |  auth, static files  |                  |
                         +----------+-----------+                  |
                                    |                              |
                         +----------v------------------------------v-----------+
                         |   Control service (actions, validation, audit)     |
                         |   Status snapshot  |  Event bus (fan-out)          |
                         +----------+-----------------------------+------------+
                                    |                             |
+-------------------+    +----------v-----------+      +----------v-----------+
| News layer (gold) +--->+  Orchestrator loops  +<---->+  AI layer (OpenRouter)|
| FF calendar (USD) |    |  bars, kill, sync,   |      |  LLM: gold sentiment  |
| RSS + gold feeds  |    |  equity, jump, health|      |  Jev: final gate      |
+-------------------+    +--+--------+-------+--+      +-----------------------+
                            |        |       |
                 +----------v--+ +---v-----+ +v-------------------+
                 | Indicators  | | Risk    | | Trade manager      |
                 | EMA, Fib,.. | | gold    | | N positions, BE,   |
                 | (unchanged) | | limits  | | trail, time, flip  |
                 +------+------+ +----+----+ +---------+----------+
                        |             |                |
                 +------v-------------v----------------v-------+
                 |   MT5 gateway (single thread) -> MT5 -> broker |
                 +--------------------+--------------------------+
                                      |
                 +--------------------v--------------------------+
                 |  MT5 panel EA (status file, STOP ALL flag)     |
                 +-----------------------------------------------+

   SQLite (signals, trades, orders, ai_verdicts, news, equity, audit, sessions)
```

### 3.1 Process model

- Everything stays in **one Python process** on one asyncio loop, as today. The FastAPI app runs as one more task (`uvicorn.Server(config).serve()`), started and stopped by the orchestrator.
- The dashboard never calls MT5 directly. It reads the status snapshot and the database, and sends actions to the control service, which goes through the existing gateway and executor. This keeps the "one MT5 thread" rule intact.
- If the web server crashes, trading continues (it is isolated like the other loops) and Telegram reports it.

### 3.2 Life of one gold trade (changes in bold)

1. Bar close on the entry timeframe for XAUUSD.
2. Pre-checks: kill switch, pause, **gold session / daily break**, **spread vs ATR**, **open gold positions below N**, **total open risk below cap**, **spacing from the last entry**, daily / total loss, trade count.
3. Indicators on the trend and entry timeframes (unchanged code).
4. Rule engine (EMA + Fibonacci, **gold-tuned parameters**).
5. Risk verification (Fib S/R, trend lines, **USD news blackout**, R:R, **margin check**).
6. **Gold sentiment** (XAU and USD scores).
7. Jev gate with the **gold snapshot**.
8. Sizing from `order_calc_profit`, half size on Jev `take_half`, **capped by the remaining open-risk budget**.
9. Mode: `auto` sends the order; `semi_auto` (or AI outage) shows an approval card **in Telegram and the dashboard**, first answer wins.
10. Execution with broker-side SL/TP.
11. Trade manager per ticket.
12. Close, P/L, summary; the **event bus** pushes it to Telegram, dashboard and panel.

---

## 4. Web dashboard

### 4.1 Technology

| Part | Choice | Why |
|---|---|---|
| Backend | **FastAPI** + **uvicorn** (plain, no `[standard]` extras) | Pure Python on top of the already-allowed pydantic, so no new compiled DLLs for Smart App Control to block. Runs inside the bot's event loop. |
| Live updates | **Server-Sent Events** (`/api/stream`) | One-way push works with the browser's built-in `EventSource`, needs no websocket library. Polling fallback every 5 s. |
| Frontend | **Plain HTML, CSS and JavaScript** (ES modules, no build step, no framework) | As requested. Served as static files from `src/fxbot/dashboard/web/`. |
| Charts | **TradingView Lightweight Charts** (Apache 2.0), vendored into the repo at a pinned version | Candles, EMA lines, Fib levels, SL/TP lines, trade markers. Vendored so it works offline on the VPS with no CDN. Equity curve and small charts drawn with the same library or plain SVG. |
| Auth (remote mode) | One user login. Password hashed with stdlib `hashlib.scrypt`, signed session cookie (HttpOnly, Secure, SameSite=Strict), CSRF token on every POST, login rate limit | No compiled crypto packages needed. |
| Hosting | Bind `127.0.0.1:8080` by default. Remote mode: still bound to localhost behind Caddy / IIS reverse proxy with HTTPS, or reached by SSH tunnel. | The bot never listens on a public port itself. |

New dependencies: `fastapi`, `uvicorn`, `itsdangerous` (signed cookies), `python-multipart` (login form). All pure Python. Each one is tested under Smart App Control in a throwaway venv first, as done in Session 6.

### 4.2 Pages

1. **Overview** (home)
   - Status bar: mode, DEMO / LIVE badge, kill switch, paused, MT5 connected, AI ok, news ok, heartbeat age, "BOT OFFLINE" when the stream goes quiet.
   - Big red **STOP ALL** button (typed confirm), Pause / Resume.
   - Tiles: balance, equity, today's P/L, open risk, trades today vs limit.
   - Risk gauges: daily loss vs limit, total drawdown vs limit, open risk vs cap, positions vs N.
   - Open positions table with live P/L, R, SL, TP, age, and a Close button per row.
   - Pending approvals with Approve / Approve half / Reject and a countdown.
   - Live event feed (same messages as Telegram).
2. **Chart**: XAUUSD candles on the entry and trend timeframes, EMA 21/50/200, the current Fibonacci leg and zone, S/R levels, trend lines, entry / SL / TP lines for open trades, markers for past entries and exits, upcoming news events as vertical lines.
3. **Signals**: every candidate with time, direction, rule score, checks passed, verification result, sentiment, Jev answer (all probabilities), final outcome and reason. Filters and a detail drawer.
4. **Trades and performance**: closed trades with P/L, R, duration, exit reason; stats (win rate, profit factor, expectancy, max drawdown, by session, by direction, by exit reason); equity curve; CSV export; period picker (today / week / month / custom).
5. **News**: upcoming USD high-impact events with blackout windows, current XAU and USD sentiment with key drivers, latest headlines.
6. **Settings and control**: mode switch (auto / semi_auto / paper, with a second confirm for auto on live), every settable value with its current value, hard-limit ceiling and a change preview (old to new), reset kill switch, manual buy / sell (risk % or lots), test signal (demo only).
7. **System**: health checks, loop errors, AI cost this month vs budget, audit log (who changed what, from which channel), log tail, links to backtest reports in `reports/`.

Layout works on a phone screen too (single column below 768 px), so it can be used from a mobile browser over the tunnel.

### 4.3 API (sketch)

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/status` | Current status snapshot |
| GET | `/api/stream` | SSE: snapshot every 2 s plus events |
| GET | `/api/positions` | Open positions |
| GET | `/api/trades?from=&to=` | Closed trades |
| GET | `/api/stats?period=` | Performance metrics |
| GET | `/api/equity?from=&to=` | Equity snapshots |
| GET | `/api/signals?limit=&outcome=` | Signals with reasons and AI answers |
| GET | `/api/bars?tf=&n=` | Candles plus indicator overlays for the chart |
| GET | `/api/news` | Events, blackout windows, sentiment, headlines |
| GET | `/api/settings` | Settable values, current values, ceilings |
| GET | `/api/audit`, `/api/health`, `/api/ai-cost` | System page |
| POST | `/api/control/stop-all` | Confirm token required |
| POST | `/api/control/reset-kill` | Confirm token required |
| POST | `/api/control/pause`, `/resume` | |
| POST | `/api/control/mode` | Confirm token required |
| POST | `/api/settings/preview`, `/api/settings/apply` | Validate, then apply with confirm token |
| POST | `/api/positions/{ticket}/close`, `/api/positions/close-all` | Confirm token required |
| POST | `/api/approvals/{id}` | approve / half / reject |
| POST | `/api/manual-trade`, `/api/test-signal` | Same rules as the Telegram versions |
| POST | `/login`, `/logout` | Remote mode only |

Every POST goes to the control service, is audited with actor `dashboard:<user>` and uses the same validation as Telegram. Risky actions use a two-step confirm (preview returns a short-lived token, apply needs it), matching Telegram's 60 s confirm.

---

## 5. Configuration changes

### 5.1 `settings.yaml` (new and changed keys)

```yaml
mode: auto                      # was semi_auto; paper and semi_auto still allowed
display_name: "Gold Bot"
symbols: [XAUUSD]
symbol_alias: {XAUUSD: XAUUSD}  # broker name, e.g. {XAUUSD: "XAUUSD.m"} or {XAUUSD: GOLD}
timeframes: {trend: H1, entry: M15}   # replaced by the G2 winner

risk:
  risk_per_trade_pct: 1.0
  max_daily_loss_pct: 3.0
  max_total_drawdown_pct: 10.0
  max_trades_per_day: 5
  max_open_positions: 5                 # N gold positions
  max_positions_per_symbol: 5
  max_total_open_risk_pct: 3.0          # sum of open risk across all gold trades: at most 3 full-size
                                        # trades at once; Jev half-size trades let more of the 5 fit
  min_entry_spacing_atr: 1.0            # new entry must be at least this far from the last one
  same_direction_only: true
  max_spread_atr: 0.15                  # replaces fixed points for gold
  max_spread_price: 0.60                # absolute ceiling in USD
  min_free_margin_pct: 50               # after the new trade
  session:                              # filled from the broker's real gold hours in G0
    daily_break_start: "23:55"
    daily_break_end: "01:05"
    friday_cutoff_hour: 21
    entry_utc_start: null
    entry_utc_end: null

strategy:
  min_sl_price: 3.0                     # USD, optional floor on the stop distance
  # other keys unchanged, values replaced by the G2 winner

news:
  blackout_currencies: [USD]            # events that block gold (optional CNY)
  always_avoid: [FOMC, Interest Rate, Non-Farm, CPI, PCE, GDP, Fed Chair, Powell]
  rss_feeds: [...]                      # current feeds plus verified gold feeds

ai:
  on_outage: approval                   # approval | skip

dashboard:
  enabled: true
  host: 127.0.0.1
  port: 8080
  remote: false                         # true = login required
  session_hours: 12
```

Dashboard credentials go in `.env` (`DASHBOARD_USER`, `DASHBOARD_PASSWORD_HASH`), created with a small helper script so the plain password is never stored.

### 5.2 `hard_limits.yaml`

Add: `max_positions_per_symbol_max: 6`, `max_total_open_risk_pct_max: 5.0`, `max_spread_atr_max`, `min_free_margin_pct_min`. Keep `risk_per_trade_pct_max: 2.0`, `max_open_positions_max: 6`, `max_daily_loss_pct_max: 5.0`, `max_total_drawdown_pct_max: 20.0`, `max_trades_per_day_max: 15` (the chosen values sit inside all of them). Same rule as before: only a hand edit on the machine can raise them, and neither Telegram nor the dashboard can.

### 5.3 Settable from Telegram and the dashboard

The existing `SETTABLE` list moves into the control service. Remove `risk.max_positions_per_currency` and `risk.max_spread_points`; add `risk.max_positions_per_symbol`, `risk.max_total_open_risk_pct`, `risk.min_entry_spacing_atr`, `risk.max_spread_atr`, `ai.on_outage`.

---

## 6. File-by-file change list

| File | Change |
|---|---|
| `config/settings.yaml`, `config/hard_limits.yaml`, `.env.example` | Section 5. |
| `src/fxbot/config.py` | New fields and validators (dashboard, gold risk keys, symbol alias, `on_outage`), hard-limit checks for the new keys. |
| `src/fxbot/risk/limits.py` | Replace "one position per symbol" and per-currency exposure with N per symbol, total open risk cap, entry spacing, same-direction switch. Gold daily break in `session_block`. |
| `src/fxbot/risk/verification.py` | Spread vs ATR and price ceiling, margin check result passed in from the executor. |
| `src/fxbot/risk/sizing.py` | Cap lots by the remaining open-risk budget. |
| `src/fxbot/trading/executor.py` | `order_calc_margin` free-margin check, symbol alias resolution, `close_position` used per ticket by the dashboard. |
| `src/fxbot/trading/live_manager.py`, `management.py` | Manage several tickets on one symbol independently. |
| `src/fxbot/core/pipeline.py` | Gold pre-checks, `on_outage` switch, approvals published to the event bus (Telegram and dashboard), `leg_id` per setup still prevents duplicate entries. |
| `src/fxbot/core/orchestrator.py` | Start / stop the web server task, build the status snapshot, use the event bus, use the control service for Stop All. |
| `src/fxbot/core/notifier.py` | Becomes a publisher on the event bus; Telegram and dashboard subscribe. |
| `src/fxbot/core/events.py` (new) | Event types and in-process pub/sub. |
| `src/fxbot/core/snapshot_service.py` (new) | Shared status snapshot. |
| `src/fxbot/control/` (new) | `actions.py`, `settings.py` (moved from `telegram/logic.py`), `confirm.py`, `audit.py`. |
| `src/fxbot/telegram/bot.py`, `logic.py` | Call the control service instead of doing the work themselves. Commands and texts stay the same. Pair arguments default to XAUUSD. |
| `src/fxbot/dashboard/status_writer.py` | Reads from the status snapshot; adds open risk and positions vs N. |
| `src/fxbot/dashboard/server.py` (new) | FastAPI app, routes, SSE, auth, static files. |
| `src/fxbot/dashboard/auth.py` (new) | scrypt hashing, sessions, CSRF, rate limit. |
| `src/fxbot/dashboard/web/` (new) | `index.html`, `css/app.css`, `js/app.js`, `js/api.js`, `js/pages/*.js`, `vendor/lightweight-charts.standalone.production.js`. |
| `src/fxbot/news/calendar.py` | `blackout_currencies` instead of only the two codes in the symbol name. |
| `src/fxbot/news/sentiment.py`, `rss.py` | Gold prompt and filter (XAU score plus USD), extra gold keywords (Kitco, ETF flows, central bank purchases, real yields). |
| `src/fxbot/ai/snapshot.py`, `jev_gate.py` | Gold snapshot fields; question wording mentions gold drivers. |
| `src/fxbot/backtest/engine.py` | Swap cost, N positions, open-risk cap, spread vs ATR rule, gold session. |
| `scripts/gold_research.py` (new) | Gold-only sweep for the three families with the pre-registered rule. |
| `scripts/gold_holdout.py` (new) | Hold-out test of the selected setting. |
| `scripts/make_dashboard_password.py` (new) | Writes the hash for `.env`. |
| `scripts/install_service.ps1` (new) | VPS service (NSSM), auto-start. |
| `mql5/FxBotPanel.mq5` | Gold-only layout, several positions, open risk line. Still display only. |
| `run_fxbot.bat` | Default mode `auto` on demo, prints the dashboard URL. |
| `tests/` | See section 9. |

---

## 7. Implementation phases

Phases are named G0 to G9 so they do not clash with the forex phases in `PROGRESS.md`.

### Phase G0: Gold discovery (2 to 3 days)

- [ ] Check the demo account's margin mode (`account_info().margin_mode`). Up to 5 positions on one symbol needs a **hedging** account; on a netting account the bot forces N = 1 and warns.
- [ ] Read the broker's XAUUSD spec on the demo account: digits, contract size, volume step, stops / freeze level, filling modes, **swap long / short and triple-swap day**, **margin per lot**, **trading hours and daily break** (`symbol_info().trade_sessions` / terminal Specification window).
- [ ] Measure the real spread distribution by hour (tick data, 2 weeks), to set `max_spread_atr` and the session filter.
- [ ] Re-fetch XAUUSD history on M15, H1, H4, D1 to the deepest the server allows (H4/D1 already go back to 2010).
- [ ] Find and verify 2 or 3 gold-focused RSS feeds with `spike_news.py`.
- [ ] Test `fastapi`, `uvicorn`, `itsdangerous`, `python-multipart` under Smart App Control in a throwaway venv.
- [ ] Draft the SoW change note: gold only, web dashboard added.

Exit: gold spec, hours, swap and spread profile written into `PROGRESS.md`; new packages load on this PC.

### Phase G1: Gold adaptation of the core (1 week)

- [ ] Config changes (section 5) with validation and hard limits.
- [ ] Risk limits for N positions, open-risk cap, spacing, same-direction switch, spread vs ATR, margin check, gold session / daily break.
- [ ] Sizing capped by the open-risk budget.
- [ ] Multi-ticket trade management and reconciliation.
- [ ] News: USD blackout for gold, gold sentiment prompt and filter, gold keywords.
- [ ] Jev gold snapshot.
- [ ] Symbol alias support everywhere a symbol name reaches MT5.
- [ ] Unit tests for every new rule (section 9).

Exit: all tests pass, paper mode runs on demo XAUUSD for 24 h with bar closes, news, sentiment and Jev logged.

### Phase G2: Gold backtest research and go / no-go gate (1 to 2 weeks)

- [ ] Add swap, N positions, open-risk cap and the gold session to the backtester.
- [ ] Backtest with the chosen risk settings: 1% per trade, up to 5 open, 5 per day, 3% open-risk cap.
- [ ] **Commit the selection rule and pass criteria before running** (as done in commit `b76467d`). Confirmed by Nishit on 13 Nov 2026:
  - In-sample selection: highest expectancy among settings with at least 100 trades.
  - Out-of-sample pass: profit factor at least 1.15, expectancy above 0, max drawdown below 20%, at least 60 trades.
  - Hold-out pass (years never used before): profit factor at least 1.10 on at least 80 trades.
- [ ] Run the sweep on XAUUSD: M15/H1, H1/H4, H4/D1 x the existing 16 settings plus gold SL floors and session windows.
- [ ] Out-of-sample run of the selected setting, then the hold-out run.
- [ ] Jev replay on the selected setting (rules only vs rules + Jev).
- [ ] HTML report for AFS.

Exit (gate):
- **Pass**: write the winning timeframes and parameters into `settings.yaml`, continue to G7 demo in `auto`.
- **Fail**: stop. Do not run `auto` beyond demo testing. Report to AFS and decide between AFS's own rules or a different gold strategy family; the rest of the system is ready to take it.

### Phase G3: Control service, event bus, status snapshot (1 week, can run in parallel with G2)

- [ ] Move every action and the settings logic out of `telegram/` into `control/`.
- [ ] Event bus and fan-out; Telegram subscribes; nothing about Telegram changes for the user.
- [ ] Status snapshot shared by panel, Telegram and (later) dashboard.
- [ ] `ai.on_outage` switch; approvals resolvable from any channel, first answer wins, the others update to "already handled".
- [ ] All existing Telegram tests still pass unchanged (regression check for the refactor).

Exit: Telegram and the MT5 panel behave exactly as before, now through the shared layer.

### Phase G4: Dashboard backend (1 week)

- [ ] FastAPI app inside the orchestrator, isolated like the other loops.
- [ ] Read endpoints and SSE stream.
- [ ] Control endpoints with two-step confirm and audit.
- [ ] Remote mode: login, scrypt hash, signed session cookie, CSRF, login rate limit, logout; refuses to start in remote mode without a password hash.
- [ ] API tests with FastAPI's test client and the fake MT5.

Exit: every endpoint tested; Stop All from the API closes all fake positions and engages the kill switch.

### Phase G5: Dashboard frontend (1.5 to 2 weeks)

- [ ] Layout, theme (light and dark), responsive down to phone width.
- [ ] Overview, Chart, Signals, Trades and performance, News, Settings and control, System pages (section 4.2).
- [ ] Live updates via SSE with reconnect and an "offline" banner.
- [ ] Confirm dialogs for every risky action (typed "STOP" for Stop All).
- [ ] Accessible colours for profit and loss (not colour alone: signs and arrows too).

Exit: every page works against the live demo bot; actions from the dashboard show up in Telegram and the audit log, and the other way round.

### Phase G6: Integration and chaos tests (3 to 4 days)

- [ ] Same action from three channels at once (dashboard, Telegram, panel Stop All): one result, no double close.
- [ ] Kill MT5, cut the internet, block OpenRouter, restart the bot mid-trade with 2 gold positions open, crash the web server: each behaves as specified.
- [ ] Replay a gold spike (for example a past NFP minute) through the jump detector.
- [ ] Dead-man script installed as a scheduled task.

Exit: every scenario passes on demo and is written up in `PROGRESS.md`.

### Phase G7: Demo forward test (2 to 4 weeks, only after a G2 pass)

- [ ] Week 1 in `semi_auto` (approve from dashboard or Telegram), then `auto`.
- [ ] Daily review on the dashboard: signals, skips, Jev, sentiment vs outcomes, slippage and spread vs backtest.
- [ ] Recalibrate Jev confidence bands on gold data (the forex bands never allowed full size).
- [ ] Weekly report to AFS.

Exit: at least 2 weeks stable with no unhandled errors, results within the agreed tolerance of the backtest, AFS sign-off.

### Phase G8: VPS and small live (2 to 4 weeks)

**On hold**: the system runs on demo (paper money) only until a live broker is chosen. Everything below starts after that choice and a G2 pass plus G7 sign-off.

- [ ] Windows VPS near the broker, hardened; MT5 auto-login; NSSM service via `install_service.ps1`.
- [ ] Dashboard reachable only through HTTPS reverse proxy or SSH tunnel, remote mode on, strong password.
- [ ] Daily off-box backup of the DB and config.
- [ ] Repeat G0 (spec, hours, swap, spread profile, margin mode) on the chosen live broker.
- [ ] `account_type: live` with the hand-set `allow_live` flag and a confirm, minimum capital, reduced risk (for example 0.25% per trade, N = 1).
- [ ] Validate Stop All from all three channels, daily limit, jump alert and failure safe state on live.

Exit: small live runs for the agreed period with every risk rule enforced.

### Phase G9: Full live and support (ongoing)

- [ ] Raise capital, risk and N in steps within the hard limits.
- [ ] Monthly report (auto-generated, on Telegram and as a dashboard page).
- [ ] Periodic review of parameters and Jev versions; new versions tested in paper mode first.

---

## 8. Timeline

| Phase | Estimate | Can overlap with |
|---|---|---|
| G0 Gold discovery | 2 to 3 days | |
| G1 Gold adaptation | 1 week | |
| G2 Backtest and gate | 1 to 2 weeks | G3, G4, G5 |
| G3 Control layer | 1 week | G2 |
| G4 Dashboard backend | 1 week | G2 |
| G5 Dashboard frontend | 1.5 to 2 weeks | G2 |
| G6 Integration and chaos | 3 to 4 days | |
| G7 Demo | 2 to 4 weeks | |
| G8 VPS and small live | 2 to 4 weeks | |

About 5 to 6 weeks to a fully built and tested system on demo. Small live comes later, **only if G2 passes** and once a live broker is chosen.

---

## 9. Testing

- **Unit**: N-position limits, open-risk cap, spacing, same-direction switch, spread vs ATR, margin refusal, gold daily break and Friday close, sizing with the real gold `order_calc_profit` value and the open-risk cap, USD blackout for XAUUSD, gold sentiment filter, swap in the backtest, symbol alias.
- **Control layer**: every action, validation against hard limits, confirm expiry, audit actor per channel, first-answer-wins approvals.
- **API**: every endpoint, auth (no session = 401, bad CSRF = 403, rate-limited login), confirm tokens, SSE stream format.
- **Frontend**: manual test checklist per page plus a small smoke script that loads each page and checks for JS errors.
- **Regression**: all 127 existing tests keep passing; a fixed gold backtest dataset with known results.
- **Chaos on demo**: section G6.
- **Paper mode** before any new parameter or Jev version reaches a real account.

---

## 10. Open questions

Answered on 13 Nov 2026 (see section 1.1): demo account only, risk settings, G2 pass criteria, one dashboard login, keep the `fxbot` package name, SoW changes approved. G0 also includes a check that the demo account is a hedging account, which 5 open positions on one symbol need.

Still open:

1. **Live broker**: which broker and server, the exact gold symbol name, commission per lot, hedging or netting. Needed only before Phase G8; until then the system stays on demo.
2. **Trading hours**: no preference given, so the G2 backtest decides (any time vs London and New York hours only).

---

## 11. Key risks and mitigations

| Risk | Mitigation |
|---|---|
| EMA + Fibonacci has no edge on gold either | Pre-registered G2 gate; no `auto` on real money without a pass; rules are pluggable. |
| Gold volatility and spikes (US data, geopolitics) | USD blackout, spread vs ATR filter, jump detector retuned on gold, broker-side SL/TP always, open-risk cap. |
| Several positions stacking risk | Total open-risk cap, entry spacing, same-direction switch, hard ceiling on N. |
| Netting account merges positions | Detect account margin mode at startup; force N = 1 on netting accounts and warn. |
| Wrong `tick_value` on some servers | Sizing already uses `order_calc_profit` (regression test exists). |
| Swap costs on multi-day holds | Swap modelled in backtest, shown per trade on the dashboard. |
| Dashboard exposed to the internet | Bound to localhost; remote only through HTTPS proxy or SSH tunnel with login, CSRF, rate limit, audit. |
| Conflicting commands from three channels | One control service with locks; first answer wins; every action audited with its channel. |
| Web server failure | Isolated task; trading, Telegram and the panel keep working. |
| New packages blocked by Smart App Control | Tested in a throwaway venv in G0; all chosen packages are pure Python. |
| Margin call on lower gold leverage | Free-margin check before every order. |
| Local PC reliability | VPS before any live money. |
