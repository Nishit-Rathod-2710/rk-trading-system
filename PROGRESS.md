# PROGRESS

Running log of what has been built, tested and decided. Newest entry first.
Phase numbers refer to [PLAN.md](PLAN.md) section 7. From Session 11 on, the project is the **gold-only** bot and
uses the gold phases G0 to G9 of the new PLAN.md; the forex phase table below is kept for history.

## Build status (Session 12, 14 Nov 2026)

**The build is complete except VPS deployment (G8).** Everything left is testing on demo: see "Testing plan" in
Session 12 below. Tests: **239 passed**, ruff clean.

## Gold status at a glance (Session 11)

| Phase | Name | Status |
|---|---|---|
| G0 | Gold discovery | **Done** ([reports/g0_gold_discovery.md](reports/g0_gold_discovery.md)) |
| G1 | Gold adaptation of the core | **Done** |
| G2 | Gold backtest and go / no-go gate | **Done: gate FAILED** ([reports/g2_results.md](reports/g2_results.md)) |
| G3 | Control service, event bus, status snapshot | **Done** |
| G4 | Dashboard backend | **Done** (FastAPI inside the bot, http://127.0.0.1:8080, paper-mode check on demo passed) |
| G5 | Dashboard frontend | **Done** (tested against a mock backend) |
| G6 | Integration and chaos tests | Not started |
| G7 | Demo forward test | Decided: demo-run EMA + Fibonacci anyway, as a system test (no proven edge) |
| G8 | VPS and small live | On hold: no live broker chosen |
| G9 | Full live | Not started |

## Forex status at a glance (up to Session 10)

| Phase | Name | Status |
|---|---|---|
| 0 | Setup, discovery, spikes | **Done** (only open item: AFS answers to SoW questions) |
| 1 | Core foundation | **Done** (orchestrator, loops, entry point; paper smoke runs on demo) |
| 2 | Indicator engine | Done, unit tested. MT5 cross-check script ready, runs once the panel EA is attached |
| 3 | Strategy rules and risk engine | **Done** |
| 4 | Backtesting engine | **Done.** Research finished (Session 8): **no variant of the EMA + Fibonacci strategy has an edge**, including on a 10-year hold-out |
| 5 | News and AI layer | **Done** (calendar, RSS, DeepSeek sentiment, sentiment filter, Jev gate; live-tested) |
| 6 | Execution and trade management | **Done in code** (executor, live pipeline, live manager; fake-MT5 tests). First real demo order placed and closed via Telegram (Session 9) |
| 7 | Telegram bot | **Done** (all commands, approvals, confirms, audit; live start/stop messages verified) |
| 8 | MT5 chart panel and fail-safes | **Done in code** (EA compiled, status file live, jump detector, watchdog, dead-man). Attach EA to see it |
| 9 | Demo trading | Not started: needs a strategy with a proven edge (AFS rules or a new strategy family) |
| 10 | VPS and small live | Not started |
| 11 | Full live and support | Not started |

## Blocked on Nishit

1. **AFS's own trading rules**: SoW questions A1 and A2 (their current UK AI tool, and 2 or 3 example "good" trades). Still the most important open input.
2. ~~Turn on the Algo Trading button~~ Done: first real demo order placed and closed on 10 Nov (Session 9).
3. **Attach the panel EA**: in MT5, Navigator, Expert Advisors, `fxbot`, drag `FxBotPanel` onto a EURUSD M15 chart (allow DLL: not needed; Algo Trading: not needed, it never trades). Then run `scripts\compare_mt5_indicators.py`.
4. Optional: try the Telegram commands (`/help`, `/status`) next time the bot runs.
5. **New 5,000 USD demo account** (18 Nov): open it in MT5 (File, Open an Account, MetaQuotes-Demo, deposit 5,000,
   leverage 1:100) and put `MT5_LOGIN`, `MT5_PASSWORD`, `MT5_SERVER` in `.env`. The bot resets its equity marks
   by itself when it sees the new login.

---

## 2026-12-30: Session 27 (wider trailing gap)

Nishit: widen the trailing gap. `trade_management.live_trail` now starts at +20 USD, 15 USD behind (5 USD locked), and
narrows to 10 USD at +40 USD (was 8 to 5 USD from +10). Same backtest as Session 26: net 565 USD instead of 243, PF 1.19
instead of 1.08; the rules before Session 26 made 1,197 USD. The best of only four gaps tried on one period.

## 2026-12-29: Session 26 (scale-in, live trailing stop, booking in consolidation)

Nishit: add trades up to 3 or 4 while in profit (0.10 lot in total, inside the day loss limit), a trailing stop from a 10
USD price move, and part booking when price goes flat. His choices: the gap tightens with profit, the target goes from
1.5R to 2.5R once trailing is on, half of the trades close in consolidation, the 0.10 lot total is for bot trades only.
Branch `feature/scale-in-live-trailing-consolidation`.

- **Scale-in** (`risk.max_bot_positions: 4`, `max_total_bot_lots: 0.10` with a hard limit, `scale_in_only_in_profit`): a
  further bot trade only while every open bot trade is in profit. Manual trades are neither counted nor held back. The
  entry spacing (1 ATR) and same-direction rules stay, and add-on trades still wait until every open stop is safe.
- **Day loss limit, two gaps closed**: open profit could hide a loss already booked today, and the 2x budget exception for
  the 0.01 lot could pass the room left for the day. Both now count (`daily_loss_room_pct`, `size_from_loss_per_lot`).
- **Live trailing stop** (`trade_management.live_trail`, orchestrator loop `trail`, every 2 s): from +10 USD, 8 USD behind,
  narrowing to 5 USD at +20 USD. Replaces the 2.5 ATR trailing stop, off inside the daily break. Telegram hears only the
  start. All stop changes go through `LiveManager._modify`, so a slow Jev review cannot loosen a stop moved meanwhile.
- **Consolidation** (`trade_management.consolidation`): 6 M15 bars inside 1.5 ATR (the calmest 14% of active hours). Half of
  the 0.01 lot trades close, most profitable first; larger trades are split; a single 0.01 lot trade goes to breakeven.
  Once per flat stretch. Exit reason `consolidation`.
- Nine new values can be changed on the dashboard and with /set.
- **Backtest: less profit than before** (`scripts/scale_in_trail_backtest.py`, May to Dec 2026, M5 clock, 0.01 lot, no Jev,
  news or add-ons): net 1,197 to 243 USD, PF 1.36 to 1.08, win rate 50% to 61%, average win 22 to 11 USD, average loss
  about 16 USD both times. Alone: scale-in 1,228, trailing 474, consolidation 694 USD. Wider gaps on the same data: 12
  to 8 USD from +15: 348; 15 to 10 USD from +20: 565 USD.

## 2026-12-24: Session 25 (Pending orders card on the Overview page)

Nishit: a Pending orders card on the Overview tab in place of the Pending approvals card.

- The card lists every setup the bot is waiting to open (side, strategy, entry, SL, TP, lots, status, expiry), from
  `GET /api/pending`, refreshed every 30 s. "Details" opens the full table on the Trades page.
- Trades that need an approval are at the top of the same card with Approve / Approve half / Reject and the countdown:
  it is the only place in the dashboard to answer them.
- Checked in Edge against the mock server: 12 of 12 page checks (Overview and Trades), reject works. Dashboard and
  pending tests: 28 passed.

## 2026-12-24: Session 24 (M5 crossover on the demo bot, manual trades without the 0.01 cap)

Nishit: "yes, add the M5 rule to the demo bot. Also remove the cap of 0.01 lot on manual trade". Loss stops unchanged.

- **`strategy.crossover_m5`**: EMA 21 / SMA 50 cross on M5, entry at the retest, 3 ATR stop, 1.5R, 12 h limit, 0.01 lot, no
  EMA / MACD / RSI or H1 trend checks (the version that passed). Same limits, news blackout, spread check and Jev as the
  other rules. New options on both crossovers: `filters`, `one_per_day` (false = one decision per cross).
- **Timing**: `check_bars` now looks at the M5 bar on every check, not only at M15 closes. Its trades are managed on M5
  bars (rules only); Jev reviews them at the M15 close with the others. Shown under Pending orders too.
- **Manual trades**: `risk.manual_max_lots: 0.5` (dashboard and Telegram), the client's hard limit as before; the 0.1 lot per
  1,000 USD and 2% risk limits still apply. The bot itself stays at `risk.max_lots: 0.01`, add-ons included.
- **Backtest next to the live rules** (`scripts/m5_live_combo.py`, live limits, no Jev / news / add-ons / daily minimum),
  May to Dec 2026: 1.0 to 2.4 trades a day, PF 1.09 to 1.35, net +207 to +1,152 USD, max drop 339 to 235 USD. Aug 2025
  to Apr 2026: PF 1.35 to 1.19, net unchanged (+808 USD). A demo forward test, not a proven edge (see Session 23).
- Tests: 390 passed, 1 failed (the same old dashboard address test). The live evaluator on the last 600 bars gave the
  backtest's signals at all 400 sampled real M5 bars. **Not on the VPS until it is deployed.**

## 2026-12-24: Session 23 (0.01 lot cap, M5 backtest)

Nishit: "start task 2 with the 0.01 lot cap and M5 backtest". Live entries and the loss stops are unchanged.

- **0.01 lot**: `risk.max_lots` 0.5 to 0.01 (every trade, add-ons and manual trades included; manual trades freed again in Session 24). The 0.5 hard limit stays.
  Not on the VPS yet: deploy, or set "Max lots per trade" to 0.01 on the dashboard Settings page.
- **M5 history**: STARTRADER demo, 28 Jul 2025 to 23 Dec 2026 (the terminal keeps 100,000 bars), in `data/history_m5`.
- **`scripts/m5_research.py`** (pass mark fixed first in `reports/m5_preregistration.md`; train Aug 2025 to Apr 2026, test
  May to Dec 2026; no Jev, no news blackout; 0.20 USD spread floor plus slippage; 0.01 lot). The mask signals were
  checked against the live evaluators: 0 mismatches on 1,500 bars.
  - 65 rule settings at 1R and 1.5R: only the EMA 21 / SMA 50 cross with retest (3 ATR stop, no filters) passes, at
    both targets (test PF 1.25 / 1.27, 2.8 a day). Weak evidence: best of 65, t about 2, train and test results of the
    settings are unrelated (correlation 0.02), and on M15 from Oct 2022 to Jul 2025 the same rule loses (PF 0.95).
  - Best five rules together at 1.5R, trades a day / test PF: 3.2 / 1.11 under the live limits (last 3 months 0.80), 8.4 /
    1.04 without the loss stops, 14.2 / 1.06 also without entry spacing and same direction only (about break-even).
  - Every rule together without the loss stops: 19.5 a day, test PF 1.01. 1.5R did better than 1R in most sets.
  - The weekly stop is what caps the count: 8 losses a week at about 50% wins is about 16 trades a week, 3 a day.
  - The live M15 crossover also allows only one buy and one sell decision a day (`crossover_leg` is per day).
- Tests: 384 passed, 1 failed (`test_dashboard_url_uses_https_and_a_readable_host`, failing before this work too).

## 2026-12-23: Session 22 (report exports, pending orders; branch `feature/report-exports-pending-orders`)

- **Export menu** on the Trades page: PDF, Word, Excel or CSV of the period on screen (`dashboard/exports.py`, built in a
  thread so a long file does not hold up the bot). New packages: openpyxl, python-docx, reportlab (with lxml and
  pillow; all load under Smart App Control). **The VPS needs `deploy\setup_vps.ps1` run again after the update**;
  without it the bot and CSV still work and the other formats say what is missing.
- **Pending orders** on the Trades page (`core/pending.py`, `GET /api/pending`): setups waiting for their retest
  (London, crossover, smc, tline), the daily minimum trade, open approval cards and real MT5 pending orders. View
  only: entries are still market orders and no trading rule changed. The strategies' own passes report the armed
  setup, and tests check that every entry was listed as waiting one bar earlier.
- Not changed, plan only: 0.01 lot and more trades a day. Lots above 0.01 come from risk-based sizing
  (`risk.max_lots` is 0.5).
- Known: `test_dashboard_url_uses_https_and_a_readable_host` fails since before this branch (the orchestrator now
  returns the VPS address, the test expects a placeholder).

---

## 2026-12-16: Session 21 (quieter Telegram, multi-strategy setups; branch `feature/multi-strategy-quiet-telegram`)

### Telegram (dashboard unchanged)
- MT5 and system messages no longer go to Telegram: loop errors (such as "Error in snapshot loop: MT5 initialize
  failed: Authorization failed"), watchdog "SYSTEM PROBLEM" / "System healthy again", dashboard down / back and news
  startup problems. They carry `not_for_telegram` in the event data, so the dashboard and the log still show them.
  Trade problems (Order FAILED, could not close), jump alerts, kill switch and loss pauses still go out.
- The "No trade opened today ... daily minimum trade was skipped" note is kept off Telegram. It also fired wrongly at
  market open: the server day rolls over at 22:00 UTC, after the 20:00 UTC cutoff.
- No daily report on Saturday or Sunday (report time zone, IST). The monthly report is unchanged.

### Multi-strategy
Nishit's list of 12 strategies. Picked 4 that can be coded objectively for gold on M15 / H1 (head and shoulders:
too rare and sell-only; scalping: spread and the M15 bar-close design), in `strategy/setups.py`:
`smc` (structure break / change of character, entry on the pullback into the fair value gap or order block; covers
order block, FVG, CHoCH, reversal), `zone` (support / resistance, supply / demand zone bounce), `tline` (trendline
breakout and retest), `emafib` (EMA bounce in the Fibonacci 0.5 to 0.618 zone). One causal pass per setup; the full
history masks and the bar-by-bar evaluator agree (tested).

Live: `strategy.setups.<name>` (enabled, entry / trend TF, client filters on or off, own risk %, own time limit,
params). Each runs at the close of its own entry bar (`Orchestrator._setup_bars`, `Pipeline.on_bar_close_setup`)
after London and the crossover, through the same limits, verification, news blackout and Jev. Trades carry
`strategy` = the setup name; setups on another entry TF or with their own time limit are managed on their own bars
(`LiveManager._own_management`, shared with the crossover). The backtester now applies `context.size_factor`.

Research (`scripts/multi_research.py`; pre-registrations `reports/multi_preregistration.md` and
`reports/multi2_preregistration.md`; history from the STARTRADER demo terminal, M15 from Sep 2022). Live settings
(2% risk, management, limits), no Jev, no news blackout. Chosen on 2022-10 to 2025-06, tested on 2025-07 to
16 Dec 2026. Pass: PF >= 1.2, max DD < 20%, >= 0.8 trades a week, in-sample PF >= 1.1 (round 2 also: last 6 months
PF >= 1.0).

| Strategy | Round | Test PF | Test max DD | Trades a week | Last 6 months PF | Result |
|---|---|---|---|---|---|---|
| London breakout (live) | 1 | 1.42 | 7.8% | 1.1 | 1.21 | PASS |
| Crossover M15 (live) | 1 | 1.19 | 30.5% | 3.2 | 1.01 | fail (in-sample PF 0.79) |
| smc / zone / tline / emafib, all day, M15 / H1 | 1 | 0.94 to 0.99 | 25 to 52% | | | all fail |
| tline: H1 entry, H4 trend, swing stop, 3R | 2 | 2.19 | 10.2% | 0.9 | 1.96 | PASS, enabled |
| smc: M15, order block, any break, filters on, 07 to 17 UTC | 2 | 1.36 | 17.1% | 1.0 | 1.43 | PASS, enabled |
| zone: H1 / H4, 07 to 17 UTC | 2 | 1.31 | 15.1% | 0.9 | 0.95 | fail, off |
| emafib: M15, 07 to 17 UTC | 2 | 1.50 | 12.2% | 0.7 | 1.63 | fail (frequency), off |

Together (M15 strategies in one run, shared limits): London + crossover + smc, test period PF 1.24, +5,656 USD,
max DD 24.5%; last 6 months PF 1.14. Without the crossover: PF 1.52, DD 12.6% (last 6 months PF 1.69, DD 7.8%).
The crossover is most of the drawdown and lost money in 2022-10 to 2025-06 (PF 0.86 with London, DD 61%); Nishit
chose to keep it running. Round 2 had already seen the test period in round 1, so smc and tline are demo forward
tests, not proven edges.

### Tested
- `tests/test_telegram_quiet.py` (5), `tests/test_setups.py` (18: no lookahead, window equals full history,
  prefilter equals evaluator, config validation, real config, live trade label and own risk, own time limit,
  orchestrator runs each setup once per bar). Full suite 369 passed. `test_dashboard_tls.py::
  test_dashboard_url_uses_https_and_a_readable_host` fails on this server already on main (it resolves the public IP).

### Then: every target to 1.5R (Nishit: targets too far, trades reverse before reaching them)
- Checked first. Backtests 2022-10 to 16 Dec 2026: far targets are rarely hit (London 2.5R: 3 of 231 trades; most
  London trades end on the 12 h limit). About 1 in 5 losers was 0.5R to 1R up before reversing; most losers never
  got 0.5R. The 2 live losses got 0.31R and 0.02R in favour, so no target would have been reached.
- Sweep (`reports/tp_sweep.csv`, older data / test period / last 6 months PF at 1.5R vs before): London 1.15 / 1.29 /
  1.11 vs 1.19 / 1.42 / 1.21; smc 1.05 / 1.18 / 1.05 vs 1.28 / 1.36 / 1.43; tline 1.24 / 1.73 / 1.49 vs 1.46 / 2.19 /
  1.95; crossover 0.80 / 1.12 / 0.93 vs 0.79 / 1.19 / 1.01. Win rate up a few points, total profit down; smc no longer
  meets the 1.2 pass mark. An earlier profit lock (+0.6R) did not help either. Shown to Nishit, who chose 1.5R for all.
- Done: London, crossover, smc, tline, zone, emafib and add-ons at `tp_r: 1.5` (daily minimum already 1.5R). The
  whole trade now closes at the target before the half close at +1.5R, so the trailing stop rarely runs.
  `verify` accepts a reward:risk of exactly the minimum (1e-6 tolerance: 1.5R could compute as 1.4999999).
- Tests: `test_every_target_is_one_and_a_half_r_and_passes_verification`; the add-on test now expects 1.5R.

### Seen in the logs (not changed)
- 162 Telegram sends failed with "Chat not found" (4 to 11 Dec): check `TELEGRAM_ALLOWED_CHAT_IDS` on the bot PC.
- fxstreet RSS feeds return 403 and the Federal Reserve feed 404 on every refresh.

---

## 2026-12-03: Session 20 (daily minimum trade and VPS deployment, merged to main)

### Done
- **Daily minimum trade** (`strategy.daily_min`, Nishit's request: demo testing wants at least one trade a server day):
  if nothing has opened by 12:00 UTC, `Pipeline.on_bar_close_daily_min` places a small trend trade (H1 EMA 9 vs 36
  direction, market entry on M15, stop 1.5 ATR, target 1.5R, risk 0.5%, half of that when the H1 close is on the wrong
  side of EMA 200) and retries each M15 bar until 20:00 UTC. Labelled `strategy = daily_min`. It skips only the retest,
  MACD and RSI checks. Every safety step still applies: pause / kill switch (so the 2-in-a-row and 5-a-week loss rules and
  the 5% day loss), 3 trades a day, news blackout, spread, margin, lot cap, same-direction rule. Jev may only shrink it
  (a Jev skip becomes half size) unless it rates the news risk high; a Jev outage does not stop it. After the cutoff one
  Telegram note says why the day stayed empty. Hard ceiling `daily_min_risk_pct_max: 1.0`.
- Target is `max(1.5R, min_reward_risk * 1.0001)`, so float rounding never trips the 1.5 minimum reward:risk check.
- Not in the backtester (live only), so there are no backtest figures for it. It is a testing aid, not a proven edge.
- **Deployment** for a Contabo Windows VPS: `DEPLOY.md` (plain steps), `deploy/setup_vps.ps1` (Python, venv, locked
  packages, `.env`, scheduled tasks), `deploy/run_forever.bat` (restart after any exit, `deploy\STOP` file to stop),
  `deploy/requirements-lock.txt` (the tested versions). The MetaTrader5 package needs Windows: no Linux VPS.

- **Remote dashboard over HTTPS** (VPS, phone / laptop access): plain HTTP cannot carry the login (the session cookie is
  Secure, browsers drop it over HTTP), so `dashboard.tls_cert` / `tls_key` make uvicorn serve HTTPS;
  `scripts/make_dashboard_cert.py --ip <VPS IP>` makes a self-signed certificate (package `cryptography`, pinned <47:
  51.x was blocked by Smart App Control on the dev PC). New git-ignored `config/settings.local.yaml` is merged over
  `settings.yaml` for per-machine settings (hard limits still checked after the merge), so code updates never overwrite
  the VPS dashboard settings. Steps in DEPLOY.md section E. `tests/test_dashboard_tls.py` (6 tests incl. a real HTTPS login).

### Tested
- `tests/test_daily_min.py` (13 tests: real config and ceiling, buy and sell, start hour, already traded today, Jev skip
  overruled / news risk high / outage, pause then retry, wide spread, cutoff note once, off switch). Older tests keep it
  off in `conftest.py`. Full suite 346 passed, ruff clean.

---

## 2026-12-02: Session 19 (client precaution rules, branch `client-precautions`)

Source: the client's list of 2 Dec 2026 (indicators RSI, MACD, EMA 9 / 36 / 200 plus 7 precaution points) and
Nishit's answers to the design questions.

### Done
| Client point | What the bot does now | Where |
|---|---|---|
| Indicators RSI, MACD, EMA 9 / 36 / 200 | Every automated entry (London, crossover, add-on) also needs: H1 close beyond EMA 200 and EMA 9 beyond EMA 36, M15 MACD histogram on the trade's side of 0, M15 RSI(14) 50 to 70 for a buy (30 to 50 for a sell). EMA 9 / 36 / 200 also replace 21 / 50 / 200 in the London and add-on trend checks and on the dashboard chart | `strategy/filters.py`, `strategy.filters`, `strategy.ema` |
| 1. Max 1 to 3 trades a day | `max_trades_per_day: 3` (add-ons count); hard ceiling 3 | `risk`, `hard_limits.yaml` |
| 2. Day loss max 5% | `max_daily_loss_pct: 5`; also a budget: a new trade may only risk what is left of the 5% after today's loss and the open trades' risk. Risk per trade 5% to **2%** (Jev up to 2.5%, crossover no longer 1%), open-risk cap 5%; hard ceiling 5% | `risk/limits.py` |
| 3. 2 losses in a row: no more trades that day | `max_losses_in_row_per_day: 2` (losses closed today); pauses at once with a Telegram alert, resumes at the next server day | `risk/limits.py`, `Pipeline.check_loss_rules` |
| 4. First stop move above the entry, then trail | At +1R the stop goes to entry + 0.2R (plus spread), then the 2.5 ATR trailing stop takes over; booking half at +1.5R stays | `trade_management.lock_profit`, `trading/management.py` |
| 5. Entry at the retest | The breakout / cross bar only arms a setup; entry at the first of the next 8 M15 bars that comes back within 0.3 ATR of the broken level (London: Asian range side, crossover: EMA 9) and closes back beyond it, bar coloured with the trade. Dropped on a close 0.3 ATR through the level, on expiry, at the end of the London window | `strategy/retest.py`, `strategy.retest` |
| 6. Message on every trade | Telegram already sent every open, close, stop move and half close; the OPENED message now also names the strategy and lists up to 6 reasons (incl. the retest and indicator readings). WhatsApp not added (Nishit: Telegram only) | `Pipeline._signal_text` |
| 7. 5 losses in a week: system needs improvement | `max_losses_per_week: 5` (Mon to Fri server time): no new entries until Monday, Telegram alert "SYSTEM NEEDS IMPROVEMENT", open trades still managed. A manual /resume overrides (earlier losses stop counting) | `risk/limits.py`, `Pipeline.apply_limit_action`, `ControlService.resume` |

- Loss rules are checked right after a trade closes (`Orchestrator.sync`), not only at the next signal.
- The backtester applies the same limits, profit lock and loss rules; `filters.with_filters` wraps an evaluator.
- `scripts/client_rules_backtest.py`: old rules against the client rules (information only).

### Tested
- `tests/test_client_rules.py` (29 tests: real config values and ceilings, RSI, each indicator check, retest
  masks, live and backtest evaluators agree bar by bar, limits, profit lock then trailing, pause / alert / resume
  in the live pipeline). The older tests keep the old rules via `conftest.py`. Full suite **327 passed**, ruff clean.

### Backtest, information only (no Jev, no news blackout; `scripts/client_rules_backtest.py`, 5,000 USD)
| Rule set | Period | Old rules | Client rules |
|---|---|---|---|
| London | 12 months to 13 Nov 2026 | 117 trades (2.2 a week), PF 1.38, +3,752 USD, max DD 24% | 50 trades (1.0 a week), PF 1.41, +458 USD, max DD 9% |
| London | last 6 months | 58 trades, PF 1.37, +1,599 USD, max DD 25% | 23 trades, PF 0.90, -55 USD, max DD 5% |
| Crossover | 12 months | 444 trades, PF 1.04, +2,891 USD, max DD 74% | 166 trades (3.2 a week), PF 1.13, +1,219 USD, max DD 25% |
| Crossover | last 6 months | 237 trades, PF 1.02, +506 USD, max DD 73% | 88 trades, PF 0.92, -344 USD, max DD 24% |

The old crossover row uses 5% risk (the backtester ignores the live 1% crossover setting), so its drawdown is
overstated. Each rule set runs alone here; live they share the 3 trades a day.

### Findings and decisions
- The client rules cut drawdown a lot (London 24% to 9%, crossover 74% to 25%) and trade about 60% less. Profit per
  trade (expectancy in R) is about the same over 12 months, but the last 6 months are slightly negative for both.
  Samples are small (23 and 88 trades): not a proof either way. Forward test on demo.
- Most London breakouts that retest are rejected by the H1 EMA 9 / 36 / 200 trend check (98 of about 160 in 12
  months), not by MACD or RSI.
- Not done: the crossover still runs the 23 Nov showcase timing (M15 entry, 12 h, no own trend check; the new EMA
  checks now give it an H1 trend check anyway).

---

## 2026-11-20: Session 18 (client showcase setting for the Monday 23 Nov presentation)

### Done
- No trades on 19 and 20 Nov. Every M15 close was logged as "no first close beyond the Asian range" and every
  H1 close as "no cross signal". That is normal for the London breakout (hold-out: 103 trades in 62 weeks, about
  1.7 a week). Gold's big fall came after the London window and overnight while the bot was off, and it made
  20 Nov's Asian range 112 USD wide.
- Nishit wants auto trades to show a client on Monday 23 Nov. Crossover experiment switched to a faster
  **showcase setting**: M15 entry, no trend check, 12 h limit, 1% risk (about 50 USD a trade), still next to
  London and still through Jev and all limits. Undo after the presentation (values are in the settings comment).
- Quick backtest (information only, no gate), M15 crossover at 1% risk on the live management:

| Setting | Last 3 months | Last 6 months | Last 12 months |
|---|---|---|---|
| No trend check (chosen) | 120 trades, PF 0.98, max DD 18% | 234 trades, PF 1.08 | 407 trades, PF 1.05, max DD 20% |
| With H1 trend check | 60 trades, PF 0.60 | 116 trades, PF 0.73 | 217 trades, PF 0.95 |

- `test_crossover_experiment_opens_a_labelled_trade` now pins the H1 / H4 values it was written for.

### Tested
- Config loads, hard limits pass, full suite 298 passed.

### Findings and decisions
- The showcase setting is **not tested for profit**. The client should be told these are demo trades from a
  showcase setting. The London breakout stays the strategy under forward test.
- Also seen: watchdog pauses nightly during gold's daily close (false alarm, fix offered, not made), short
  MetaQuotes-Demo connection drops (recovered by themselves), and two skipped M15 checks on 20 Nov around
  08:45 to 09:15 UTC (the PC seems to have paused).

---

## 2026-11-18: Session 17 (research round s5: four new strategies on the 5,000 USD settings, all FAILED)

- Nishit asked for new strategies: all four families offered, strict pre-registered gate, demo bot unchanged unless
  he decides. Pre-registration `reports/s5_preregistration.md` (read-only, SHA-256 `305481fb...d553a` in
  `reports/s5_preregistration.sha256`), code `strategy/s5_rules.py`, runner `scripts/s5_research.py`.
- H1 / H4, in-sample 2010-2018, out-of-sample 2018 to 2022-07, hold-out 2022-07 to 2026-11, live risk (5%, 0.5 lot,
  book half + trailing). Same PF / expectancy / consistency marks as s4; drawdown mark = the 30% kill switch.
- **All four FAIL** (`reports/s5_results.md`): I trend vs range switch (OOS PF 0.92, HO 0.84), J EMA 9 / SMA 21
  crossover with H4 trend (OOS PF 0.99, HO 1.24 / +554%, but drawdowns 54% to 57%), K news momentum / fade (too
  few historical releases: no setting with 60 in-sample trades), L Bollinger squeeze (OOS PF 0.65, HO 0.81).
- Bug found and fixed before selection: K ran with an unregistered H4 trend filter (runner default); K rerun,
  addendum 1 in the results. London breakout (C) is still the only rule set that passed a gate.
- Tests: `tests/test_s5_rules.py` (prefilter equals bar-by-bar evaluate for all four, ADX, levels).

### Then: crossover (J) as a demo experiment (Nishit's choice, despite the FAIL)
- `strategy.crossover` in `config/settings.yaml`: EMA 9 / SMA 21 on H1 with the H4 trend, 3 ATR stop, 2.5R, risk
  5% like London, Jev on, next to the London breakout under the same limits. Evaluated at each H1 close
  (`Pipeline.on_bar_close_crossover`, `Orchestrator._crossover_bar`); its trades are managed on H1 bars with a 48 h
  time limit (London: M15, 12 h), as backtested.
- Trades now carry `Trade.strategy` (london | crossover | add_on | manual; DB migration); order comment
  `fxbot <strategy>`; Jev's trade memory shows `by_strategy` once both have closed trades.
- `pytest`: **296 passed**. Bot restarted 17:57 UTC with the experiment on; 18:00 bar close clean.
- To compare later: `select strategy, count(*), avg(r_multiple), sum(profit) from trades where account_login =
  5059077635 and closed_at is not null group by strategy`.

### Then: gold-only news and sentiment (Nishit: "why EUR, JPY, CAD in a gold bot?")
- The sentiment prompt still asked for EUR / JPY / GBP / CHF (forex leftover), and /news listed every stored event.
  Now: the prompt scores only XAU and USD; `NewsService.relevant_currencies()` (gold: XAU, USD) filters
  `usable_sentiment` (/status, Jev, dashboard) and `news_overview` (/news). Trading never used the other
  currencies. Test added; 297 passed. Bot restarted 18:10 UTC.
- Always-avoid list narrowed: "FOMC" matched every "FOMC Member X Speaks" (Forex Factory rates them Low), so each
  speech blocked entries for an hour and triggered the pre-news breakeven. Now only FOMC Statement / Meeting
  Minutes / Press Conference / Economic Projections, Federal Funds Rate, Fed Chair (plus the High-impact rule).
  298 passed.

## 2026-11-18: Session 16 (AFS meeting changes: 5,000 USD demo, 0.5 lot, 5% to 10% risk, trailing stop, Jev as trader)

Source: AFS demo meeting of 18 Nov 2026 (Gemini notes in the repo root) and Nishit's answers to the design questions.

### Done
- **Account and risk** (`config/settings.yaml`, `config/hard_limits.yaml`, raised by hand on Nishit's request):
  risk 5% per trade, Jev may raise a strong setup up to 10% (`ai.max_risk_pct`), lots from the risk but never
  above 0.5 (`risk.max_lots`, new hard ceiling `max_lots_max: 0.5`, plus 0.1 lot per 1,000 USD), daily loss 15%,
  total drawdown kill switch 30%, open-risk cap 10%, backtest balance 5,000.
- **New account detection** (`Pipeline.check_account_switch`, run at startup): a new MT5 login resets the stored
  start, peak and day-start equity (the old 97k peak would have tripped the kill switch at once) and says so on
  Telegram. Trades now carry `account_login` (DB migration adds the column), so trades-per-day, the loss-streak
  cooldown and Jev's memory only use the current account.
- **Book half + trailing stop** (`trading/management.py`, live and backtest): at +1.5R close half, stop to
  breakeven, take the target off; the rest trails 2.5 x M15 ATR behind price. Live partial close keeps the MT5
  ticket (`LiveManager._book_partial`); a position too small to split gets breakeven instead.
- **Jev thinks like a trader** (`ai/jev_gate.py`): checklist prompt (higher timeframe, location, session, Forex
  Factory news and sentiment, own past results), new answers `take_strong` and `chasing`. `risk_factor` maps
  half 0.5, take 1.0, strong 1.0 to 2.0 by confidence above 7.
- **Trade memory** (`ai/memory.py`): win rate, average R, by direction / session / exit / Jev decision, the same
  setup as now, streak and the last 8 trades, all pre-computed, in every Jev request as `past_trades`. OpenRouter's
  Decisions API has no feedback channel, so this is how Jev learns from history.
- **Jev minds open trades** (`ai/jev_manage.py`, `LiveManager._jev_review`): at every M15 bar close hold, tighten,
  book half or close; code refuses anything that adds risk and needs 55% probability. Logged as `jev_manage`.
- **Add-ons in a trend** (`Pipeline.addon_candidate`): once every open trade is safe at breakeven and the H1 trend
  still agrees, a same-direction candidate (2 ATR stop, 2.5R) goes through all normal checks and the Jev gate.
- **Forex Factory**: events keep forecast / previous; Jev gets the upcoming and just-released USD events
  (`BlackoutCalendar.events_view`); PPI, Unemployment and Retail Sales added to always-avoid; profitable trades
  go to breakeven 15 min before such an event (`news.protect_open_trades`). The free feed has no "actual" figure
  and Forex Factory has no API, so the released number is not scraped.

### Tested
- `pytest`: **284 passed** (14 new in `tests/test_demo_5k.py`). The test loader keeps the older tests on their
  100k / 1% baseline; `test_gold_config_values_and_hard_limits` checks the real files. `ruff`: clean.
- Fake MT5 now does partial closes like MT5 (same ticket, smaller volume).
- Real Jev calls with the new entry and manage questions: accepted (about 0.00005 USD each).
- London breakout backtest on the 5,000 USD config (no Jev), fixed 2.5R vs book half + trailing:

| Period | Exits | Trades | Win % | Exp. R | PF | Return | Max DD | Kill switch (30%) |
|---|---|---|---|---|---|---|---|---|
| 2022-09 to 2024-07 | fixed | 196 | 38.3 | -0.047 | 0.80 | -55% | 70.7% | 6x |
| 2022-09 to 2024-07 | half + trail | 196 | 39.8 | -0.064 | 0.77 | -58% | 74.3% | 5x |
| 2024-07 to 2025-09 | fixed | 100 | 58.0 | 0.136 | 1.34 | +75% | 30.3% | 1x |
| 2024-07 to 2025-09 | half + trail | 100 | 58.0 | 0.134 | 1.35 | +77% | 30.2% | 1x |
| 2025-09 to 2026-11 | fixed | 102 | 58.8 | 0.211 | 1.76 | +152% | 22.2% | 0 |
| 2025-09 to 2026-11 | half + trail | 102 | 58.8 | 0.201 | 1.67 | +136% | 22.2% | 0 |

  The new exits are about even with the fixed target (half books on only ~11% of trades; most reach 2.5R or the
  stop first). At 5% risk the drawdowns are large: 30% in the 2024-25 test, so the kill switch would have fired.

### Then: new account and Forex Factory actuals (same day)
- New demo account in `.env`: login 5059077635, MetaQuotes-Demo, 5,000 USD, 1:100, hedging. Connects. The MT5
  **Algo Trading button is off** for this login: click it green before the bot can place orders.
- **JBlanked News API tried and removed** (Forex Factory thread 1247273): it relays the Forex Factory calendar
  with the released figure, but after one free call every request returned HTTP 401 "This endpoint requires
  credits" (Forex Factory and MQL5 endpoints alike). Nishit chose to remove it. Jev still sees forecast and
  previous from the free Forex Factory feed and judges releases from the headlines sentiment and price.
  `JBLANKED_API_KEY` in `.env` is now unused.
- Bot started on the new account (auto, demo): account switch detected and equity marks reset, calendar 43
  relevant events, sentiment ran, dashboard up on http://127.0.0.1:8080/. Algo Trading button still off.
- `pytest`: **284 passed**. `ruff`: clean.
- Algo Trading button switched on by Nishit (checked).

### Next
- Watch the first demo days: Jev's manage answers (`ai_verdicts` kind `jev_manage`), partial closes, add-ons.

---

## 2026-11-17: Session 15 (branch `strategy/breakout`: five custom H1 strategies, all FAILED)

- Demo bot (London breakout) stopped at Nishit's request during the research; no positions were open.
- Five custom rule sets on gold H1/H4, 2010 to 2026 (`strategy/custom_rules.py`, `scripts/s4_research.py`):
  D Asian-range breakout, E New York range breakout, F prior-day breakout, G NR4/NR7 breakout, H false-break fade.
  Pre-registered in `reports/s4_preregistration.md` (SHA-256 e4e716ac...f228, read-only) with a stricter gate
  (OOS PF 1.25, hold-out PF 1.20, both DD < 20%, 60% of half-years positive) and no losing setting selectable.
- **All five FAIL** (`reports/s4_results.md`). Best: D, out-of-sample PF 0.97, hold-out PF 1.198.
- D picked the same setting as the M15 London test and is positive in every half-year since 2024H1, mixed before:
  the London breakout edge is tied to today's volatile gold market.
- Tests: 270 passed, ruff clean.

---

## 2026-11-17: Session 14 (branch `strategy/breakout`: breakout trend-following gate, FAILED)

### Done
- `strategy/breakout.py`: H1 channel breakout (first close beyond the N-bar high / low), trend filter from the
  trend TF, Supertrend agreement, ATR stop, R-multiple target.
- Backtester: pluggable `evaluator` / `prefilter` (EMA + Fibonacci stays the default, existing tests unchanged).
- Client lot cap: `risk.max_lots_per_1000_equity` (off by default), used by the backtester and the live executor.
- `scripts/breakout_research.py` (sweep, select, validate). Pre-registration `reports/bo_preregistration.md`
  (SHA-256 `3b5084e6...4c141dbaa3`) written and locked before any test-period run.

### Result: FAIL ([reports/bo_results.md](reports/bo_results.md))
- In-sample 2010 to 2017: 6 of 48 settings profitable; best H1/H4, 50 bars, 2 ATR, 3R target, 07-17 UTC:
  +0.066R, PF 1.06, 333 trades, 30% drawdown.
- Out-of-sample 2018-01 to 2022-07: 304 trades, PF 0.95, -0.02R, drawdown 25%: FAIL.
- Hold-out 2022-07 to 2026-11: 331 trades, PF 1.17, +0.14R, but drawdown 35%, and the profit is all long trades
  (+0.36R) while shorts lost (-0.29R): gold's bull market, not an edge.
- Same pattern as G2. `main` and the live config are unchanged.

### Tested
- `pytest`: **253 passed** (6 new in `tests/test_breakout.py`, incl. prefilter exactness). `ruff`: clean.

### Then: three more strategies, one gate each ([reports/s3_results.md](reports/s3_results.md))
- `strategy/research_rules.py` (A buy-only trend, B RSI(2) dip, C London breakout of the Asian range),
  `scripts/s3_research.py`, 7 tests. Pre-registration `reports/s3_preregistration.md` (SHA-256
  `3ed19a4a...9a988ec1`) locked before any test-period run.
- **A FAIL**: OOS 2014-2019 PF 0.88; hold-out 2020-2026 PF 1.87 but +88% vs buy-and-hold +157%.
- **B FAIL**: OOS PF 0.77, hold-out PF 0.95.
- **C PASS** (M15/H1, with H1 trend, stop at range, 2.5R, entries until 13 UTC): OOS 2024-07 to 2025-08 PF 1.43,
  +0.14R, DD 6.9%; hold-out 2025-09 to 2026-11 PF 1.77, +0.22R, DD 5.1%. Caveat: all 16 settings lost in-sample
  (2022-09 to 2024-07); it turned positive from 2024H2 as gold's Asian range grew from ~9 to ~50 USD. 5th rule
  set tested: demo forward test only, after wiring it into the live bot.

---

## 2026-11-16: Session 13 (testing step C: dashboard on the live demo bot)

### Bug found and fixed
- **News sentiment failed on every run**: `jiter` 0.19.0 (compiled, pulled in by `openai`) was blocked by Smart App
  Control ("DLL load failed while importing jiter"), so the bot ran with no sentiment. Pinned `jiter>=0.18.0,<0.19`
  in `pyproject.toml` (0.18.0 loads; `openai` 3.49 needs `>=0.16`). After the fix: sentiment refreshed, 47
  headlines, cost 0.0016 USD.

### Tested (paper mode, demo account, market open)
- All 19 dashboard read endpoints, static files and the SSE stream return 200 against the live bot.
- Panel EA attached to XAUUSD; all 7 dashboard pages clicked through by Nishit (light, dark, phone width).
- Pause and resume from the dashboard reached Telegram; `/pause` and `/resume` from Telegram reached the dashboard.
  Audit rows 239 to 246 carry the right actor (`dashboard:local`, `telegram:<chat id>`) and old / new state.
- `pytest`: **239 passed**.
- **G5 exit criterion met.**

### Step D: trade path on demo (semi_auto)
- Settings page now **autosaves** (Nishit's request): Enter or leaving the field saves, toast with Undo. Only a
  change that raises risk still shows the Apply dialog; the server says which in the new `risk_up` field of
  `POST /api/settings/preview` (`raises_risk` in `control/settings.py`, every settable key classified, tested).
- Sentiment filter: a test BUY was skipped (gold -1.02 = XAU -0.66 minus half of USD +0.72), SELL passed.
- Approvals: approved from Telegram (first trade) and from the dashboard (Telegram card then showed "already
  handled"). Sizing re-done at approval: 0.84 lots on the card, 0.87 filled after a price move, risk still 1%.
- **Breakeven**: with `breakeven_at_r` 0.1, the SL moved at the next M15 close (12:00 UTC) to 3875.16 for a sell
  at 3875.31; the trade's open risk went to 0%.
- **5-position cap**: at 0.5% risk, 5 sells opened (2.47% open risk), the 6th was skipped "5 open positions,
  limit 5".
- **3% open-risk cap**: at 1% risk, 3 sells opened (2.99%), the 4th was refused at approval (budget left 4.17
  USD, min lot needs 9.83). Its card was correct: at signal time 12.75 USD was left, enough for 0.01 lot.
- **Stop All, concurrent**: two dashboard sessions and the panel flag at the same instant. One run closed 3 of 3
  (one close per ticket), the second dashboard request got `409 busy`, kill switch ON.
- Test settings put back (audited), test keys removed from `data/runtime_overrides.json`, kill switch reset.
  Account after the tests: equity 98,205.96 USD.

### Bug found and fixed
- **A panel STOP ALL that came during or right after another Stop All was dropped silently**: the flag was deleted
  but nothing was logged, audited or sent, though the panel tells the user to watch Telegram or the dashboard.
  `check_kill_switch` now reports "MT5 panel STOP ALL: Stop All already done by ..." on every channel and audits
  it. Test extended.
- `pytest`: **241 passed**, ruff clean.

### Step E: failure tests on demo (2 positions open, about 1% risk each)
Setup: trades per day 15 and entry spacing 0 for the session; the loss-streak cooldown (3 losses after the step D
Stop All, 120 min, blocks manual trades too) was set to 99 in `settings.yaml` for the test and reverted after.
- **E4 restart mid-trade** (process killed, not a clean stop): both tickets picked up again with SL, TP, initial
  risk and source intact, one DB row each, still managed.
- **E5 web server crash** (port 8080 held by another process): `dashboard_failed`, Telegram alert "Dashboard web
  server stopped ... Trading continues", heartbeat and trade management kept running. The dashboard does not
  restart by itself; a bot restart brings it back.
- **E3 AI blocked** (invalid OpenRouter key for that process only): a test signal through Jev became an approval
  card "AI unavailable (HTTP 401)" (`ai.on_outage: approval`), `ai_ok` false with the reason. Back to OK with
  the real key.
- **E1 MT5 closed** (main window closed): `mt5_connection_lost` 12:14:20, the gateway restarted the terminal and
  reconnected at 12:14:23. Positions and panel unaffected, no alert for a 3 s gap. If MT5 is closed by hand while
  the bot runs, the bot reopens it.
- **E6 dead-man task**: installed ("GoldBot DeadMan", every 2 min, runs fine under Smart App Control). Bot stopped
  about 17:47 IST: alert at 17:50:29; restarted: recovery at 17:52:29. The task stays installed.
- **E2 internet cut**: not tested (skipped by Nishit). Still open.
- Afterwards: test positions closed, settings back to defaults (no overrides left except the old
  `risk.max_positions_per_currency`), cooldown back to 3, bot restarted in semi_auto. Equity 97,431.87 USD.

### Dashboard auto-restart and step B
- **Dashboard web server restarts by itself**: after a crash or a busy port it is retried every
  `dashboard.restart_seconds` (60, 0 = never); one alert when it goes down, one when it is back. Live check: port
  held, alert at 12:33:18, back at 12:34:19 one retry after the port was freed.
- **B1 `scripts/dashboard_smoke.py`**: Edge or Chrome headless over the DevTools protocol (standard library only),
  all 7 pages in light and dark at desktop (1366) and phone (390) width; fails on JS exceptions, console errors,
  failed or >= 400 requests, empty pages, error boxes and horizontal scroll. First run found the **Trades period
  picker 49 px wider than a phone screen** (fixed in CSS). Now 28 of 28 pass against the live bot.
- **B2 spike replay**: `scripts/fetch_spike_ticks.py` saved the real XAUUSD ticks around the **US CPI release of
  10 Nov 2026 13:30 UTC** (25,388 ticks, bid sampled every 2 s like `check_jumps`, M15 ATR 6.80) to
  `tests/fixtures/`. Replayed through the real detector (3 ATR in 60 s): **one alert at 13:30:08**, 26.02 USD down
  (3.8 ATR), nothing in the calm half hour before or the choppy half hour after, nothing when quiet. The
  `on_jump: tighten` action had no test before: now tested with this event (alert, XAUUSD paused 60 min, profitable
  sells to breakeven, the losing buy untouched, nothing closed).
- `pytest`: **247 passed**, ruff clean.

### Bug found and fixed (step E)
- **News blackout had no events after a failed calendar download.** Repeated restarts made the ForexFactory export
  answer 429; the calendar stayed empty, so a test signal passed with no news check. A failed download now loads
  this week's events from the DB (status: "calendar download failed, blackout uses N stored events"), and
  headlines and sentiment still run at startup when the calendar fails. Regression test added.
- `pytest`: **242 passed**, ruff clean.

---

## 2026-11-14: Session 12 (last build items)

### Done
- **MT5 panel for gold** (`mql5/FxBotPanel.mq5`): all open gold positions (up to `MaxPositionRows`, then
  "+N more"), open risk vs cap, positions / trades today / daily loss / drawdown vs limits (orange at 80%, red at
  100%), title from `display_name`, stale rows removed. Still display only, BOT OFFLINE and STOP ALL kept.
  Compiled with **0 errors, 0 warnings** and installed in the terminal's `MQL5\Experts\fxbot`. Not yet attached.
- **Swap and commission per trade**: new nullable `trades.swap` / `trades.commission` columns, added by an
  idempotent startup migration (`storage/db.py`, no data rewritten; already applied to `data/fxbot.db`, 8 rows
  kept). `profit` stays NET (profit + swap + commission + fee). Shown in `/api/trades`, CSV, `/api/stats`, the
  dashboard trades and positions tables, the Telegram CLOSED message and `/pnl`.
- **Monthly report** (`control/reports.py`): trades, win rate, PF, expectancy, net/gross P/L, costs, drawdown,
  skip reasons, Jev verdicts, AI cost, kill-switch / daily-limit events. Telegram `/report month [YYYY-MM]` and an
  automatic send on the 1st (IST) for the previous month, once per month across restarts. Dashboard:
  `GET /api/report/monthly` and a card on the Trades page.
- **Telegram trades by lots**: `/buy 0.05 lots`, `/buy XAUUSD 0.05 lots`, `/sell 0.1lot` (refused above the risk
  per trade or the open-risk budget). `/buy 0.5` still means 0.5% risk.
- **Dead-man installer** `scripts/install_deadman_task.ps1` (task "GoldBot DeadMan", every 2 min, `-WhatIf`,
  `-Uninstall`). Not run yet: the first run alerts on Telegram unless the bot is running. `deadman.py --dry-run`.

### Bug fixed
- `trades.closed_at` stored broker server time as UTC (2 to 3 h ahead). Now converted; older rows keep the
  shifted time.

### Testing plan (next, market open from Monday 04:30 IST)
1. Attach the panel EA to an XAUUSD chart; start the bot in paper mode; click through the dashboard; check
   actions show in Telegram and the audit log both ways.
2. Trade path on demo with `/testsignal`: open, breakeven, close, the 5-position and 3% caps, approvals.
3. Failure tests with demo positions open: MT5 closed, internet cut, AI blocked, restart mid-trade, web server
   crash, Stop All from 3 channels. Install the dead-man task.
4. Then `semi_auto` on demo for a week, then `auto`; recalibrate the Jev bands on gold data.

---

## 2026-11-13/14: Session 11 (gold conversion: G0 to G5)

### Decisions (Nishit)
- Gold only (XAUUSD), fully automated with a web dashboard (HTML/CSS/JS). PLAN.md rewritten for gold.
- Keep EMA + Fibonacci, backtest three timeframe families on gold with pre-registered criteria.
- `auto` is the default, `semi_auto` and `paper` kept. Telegram and the MT5 panel kept as they are.
- Dashboard: monitor plus full control; localhost, optional remote login (one user).
- Demo account only (no live broker yet). 1% risk per trade, up to 5 gold positions, 5 trades per day, 3% open-risk
  cap, daily loss 3%, total drawdown 10%.
- After the G2 gate failed: **demo-run EMA + Fibonacci anyway** as a system test.

### Done (by delegated agents, reviewed in the main session)
- **Environment fix**: the project `.venv` was copied from the Client project and its editable install pointed at
  `...Client\src`, so scripts and the bot loaded the Client code. Now points at this repo's `src`.
- **G0**: account is hedging (5 positions possible), 1:100. XAUUSD: contract 100 oz, `tick_value` 0.1 is wrong
  (real 1.00 per tick per lot), swap long -12.60 / short -4.60 USD per lot per night, triple on Wednesday, margin
  about the price per lot. Daily break 23:00 to 01:00 server, abnormal spreads 01:00 to 01:15. Normal spread 0.13
  USD. Settings chosen from this: break 22:55 to 01:15, `max_spread_atr` 0.10 (M15 ATR), `max_spread_price` 0.60,
  `min_sl_price` 5.0. History re-fetched (M15 from 2022-08, H1 from 2009, H4/D1 from 2004). 3 gold RSS feeds added.
  fastapi 0.162.6, uvicorn 0.54.0, itsdangerous, python-multipart load under Smart App Control.
- **G1**: gold config and hard limits, N positions per symbol, open-risk cap, entry spacing, same-direction
  switch, spread vs ATR and price ceiling, margin check, netting fallback (N = 1), symbol alias layer, multi-ticket
  management and reconciliation, USD news blackout for gold, gold sentiment (XAU minus 0.5 x USD), gold Jev
  snapshot, jump detector quiet during the daily break, Telegram pair arguments default to XAUUSD.
- **G3**: `control/` (ControlService, two-step confirm, audit with channel actor), event bus with per-subscriber
  queues and history, shared status snapshot; Telegram and the MT5 panel now go through it. Stop All runs once
  from several channels, one close order per ticket, approvals first-answer-wins.
- **G5**: dashboard frontend (7 pages, Lightweight Charts 4.2.3 vendored), API contract in
  `src/fxbot/dashboard/web/API_CONTRACT.md`, stdlib mock `scripts/dashboard_mock_server.py`.
- **G2**: backtester gained swap, N positions, open-risk cap and the gold checks. Pre-registration
  `reports/g2_preregistration.md` (SHA-256 `a719ae5a...86dc6e`, re-checked unchanged).

### G2 result: FAIL
- Only M15/H1 had settings with at least 100 in-sample trades. Selected: any hours, no slope filter, score 1.0,
  min stop 1.0 ATR, no USD floor: +0.095R, PF 1.12, 111 trades in-sample.
- Out-of-sample (2024-07 to 2025-09): 78 trades, **PF 0.84, -0.11R: FAIL**. Hold-out (2025-09 to 2026-11): 104
  trades, PF 1.33, +0.24R, but the 10% kill switch would have fired 3 times and there was a 17-loss streak.
- H4/D1 looked profitable in-sample but never reached 100 trades (same pattern that failed the forex hold-out).
- Conclusion: EMA + Fibonacci has no stable edge on gold either.

- **G4**: `dashboard/server.py` (FastAPI + uvicorn on the bot's loop, every contract endpoint, SSE), `auth.py`
  (CSRF on every POST, Host check, optional remote login with scrypt hash and rate limit), `views.py`,
  `overlays.py`, `scripts/make_dashboard_password.py`. A web-server crash never stops trading. Paper-mode check on
  the demo terminal: all read endpoints and SSE worked, pause / resume audited as `dashboard:local`, no orders.

### Bugs found and fixed
- **Gold sentiment was never used**: DeepSeek labels gold `"XAU (GOLD)"`, the filter, snapshot and Jev look up
  `"XAU"`. Codes are now normalised (`normalise_code`), and a duplicate label keeps the more confident entry.
- Dashboard status served a stale snapshot right after an action (now rebuilt after every POST).
- Confirm `expires_in` used the wrong clock.

### Tested
- `pytest`: **208 passed** (127 at the start of the session). `ruff`: clean.

### Findings
- Auto mode ran correctly but found no setup: the bot had been running about 30 minutes (2 candle checks). EURUSD "price not in the Fibonacci zone", GBPUSD "no EMA rejection trigger yet". USDJPY was paused for 60 minutes by the jump fail-safe (sudden move at 16:43 UTC). The bot did not run at all on 11 Nov (no log).

### Done
- `/testsignal SYMBOL buy|sell` (Telegram, **demo account only**, with confirm): a forced signal, SL/TP set like a manual trade, marked "TEST signal" in its reasons. It goes through exactly the same steps as a real signal (`Pipeline._process`, split out of `on_bar_close`): risk limits, verification, news blackout, sentiment, Jev gate, sizing, then the mode (paper message, approval card, or auto order). Refused on a live account.
- First `/testsignal EURUSD buy` was skipped by Jev (skip 77%, half 23%, take 0%; news risk high with CPI 45 min away; trend aligned 23%). Expected: a forced signal has rule score 0 and no passed checks.
- Added `noai` (`/testsignal EURUSD buy noai`): bypasses **only** the Jev gate, for test signals only; limits, verification, news blackout, sentiment and sizing still run. Real signals always go through Jev.
- Jev skip messages now show everything Jev said (all decision probabilities, confidence, news risk, trend alignment) instead of just "Jev decision: skip". The same line is used in OPENED and approval messages.
- Fixed two news tests that broke with the calendar: their CPI event was hard-coded on 10 Nov, which fell outside the service's 2-days-back window. Dates are now relative to today.
- Removed an unused import left by the Session 9 P/L fix.

### Tested
- `pytest`: **127 passed** (new: test signal opens an auto trade on demo; refused on live; noai skips only Jev and the skip reason is detailed). `ruff`: clean.

---

## 2026-11-10: Session 9 (manual /buy failed at order_check: fixed)

### Bug found and fixed
- Telegram `/buy EURUSD 0.1` in semi_auto failed with "order_check failed" / "MT5 returned no result, last_error (1, 'Success')".
- **Root cause**: `MT5Gateway._run` always called `fn(*args, **kwargs)`. The MetaTrader5 library's `order_check` and `order_send` reject even an empty `**{}` with `(-2, 'Unnamed arguments not allowed')` and return None. Every other MT5 function tolerates it, and the fake-MT5 tests could not catch it. So **no real order could ever have been sent** through the gateway before this fix.
- The real error was hidden because the executor asked for `last_error()` in a second gateway call, whose `terminal_info()` check reset it to "Success".
- Fix: the gateway passes kwargs only when there are some, and stores `last_error()` right after any None result (`gw.last_none_error`), which the executor now reports.
- **Second bug** (seen on the first real close, ticket 59263400319): the CLOSED message said "P/L +100,003.36 (+1006.78R)" for a +3.36 trade. `history_deals_get(date_from, date_to, position=...)` ignores `position` and returns every deal in the range, including the 100k balance deposit. Now queried by `position` only and filtered on `position_id`. The fake MT5 now mimics this quirk and holds a balance deal; the live test fails without the fix. DB row corrected to profit 3.36 (0.034R).
- A stale bot instance (started 05:04 PM, old code) was still polling Telegram and caused "Conflict: terminated by other getUpdates request". Stopped it. Only one bot instance may run at a time.
- First real demo trade done: manual BUY EURUSD 1.1 lots via Telegram, closed manually, +3.36 USD.

### Tested
- Live demo (order_check only, no order placed): the bot's exact request through `gw.call` now returns `(0, 'Done')`, margin 1,234 USD for 1.1 lots.
- `pytest`: **124 passed** (new `tests/test_gateway.py`).

### Note
- `/buy EURUSD 0.1` means **0.1% risk**, not 0.1 lots. With 100k equity that is about $99 risk, which sized to 1.1 lots for the ATR-based SL. For a 0.01 lot test, a lot-size option is needed (not built).

---

## 2026-11-10: Session 8 (strategy research results)

### Done
- `research_sweep.py` ran the full in-sample grid (2023-01 to 2025-09, 9 instruments, conservative spreads): 3 timeframe families x 16 settings = 48 runs.
- `holdout_test.py`: independent test of the one promising pattern. The pass criteria were **committed before the data was downloaded** (commit b76467d).
- `fetch_history.py` now retries while MT5 is still downloading deep history (the first hold-out fetch crashed after EURUSD for this reason). H4/D1 history for all 9 instruments now goes back to 2010.

### Results
1. **In-sample sweep, 48 settings**:

   | Family (entry / trend) | Best expectancy | Profitable settings | Notes |
   |---|---|---|---|
   | M15 / H1 | -0.011R (PF 0.97, 793 trades) | 0 of 16 | trend filter helps but not enough |
   | H1 / H4 | -0.110R (PF 0.88) | 0 of 16 | worst family |
   | H4 / D1 | +0.488R (PF 1.83, **28 trades**) | 9 of 16 | all with few trades (28 to 95) |

   - **Pre-registered rule** (highest expectancy with >= 100 trades): 0 of 35 eligible settings were profitable. Winner: H4/D1, 07-17 UTC, no slope filter, score 0.8, -0.002R in-sample.
   - Its single out-of-sample run (2025-09 to 2026-11): 42 trades, PF 1.02, +0.5%, max DD 10.7%. Break-even, no edge.
2. **Hypothesis from the sweep**: H4/D1 with the trend-strength filter (6 of 8 settings profitable in-sample, but each under 100 trades). Tested on **2012-2021, 9 instruments, never seen by any sweep**:

   | Entry hours | Score | Min stop | Trades | PF | Expectancy |
   |---|---|---|---|---|---|
   | any | 0.8 | 1.0 | 280 | 0.83 | -0.132R |
   | any | 0.8 | 2.0 | 202 | 0.99 | +0.007R |
   | any | 1.0 | 1.0 | 161 | 0.86 | -0.101R |
   | any | 1.0 | 2.0 | 127 | 0.95 | -0.023R |
   | 07-17 | 0.8 | 1.0 | 189 | 0.89 | -0.080R |
   | 07-17 | 0.8 | 2.0 | 145 | 0.92 | -0.049R |
   | 07-17 | 1.0 | 1.0 | 118 | 0.96 | -0.019R |
   | 07-17 | 1.0 | 2.0 | 93 | 0.94 | -0.028R |

   **VERDICT: FAIL** (median PF 0.93, needed > 1.10; the favourite got PF 0.96 on 118 trades, needed > 1.20). The 2023-2025 in-sample profits were luck in a favourable period.

### Findings and decisions
- Over 4 years at M15, 15 years at H4/D1, 9 instruments, 3 timeframe families, with and without session and trend-strength filters, news filter and Jev, **the EMA + Fibonacci pullback strategy as specified in the SoW does not show a tradable edge.** Results cluster around break-even before costs and slightly negative after.
- This doesn't mean the system can't work. It means **this rule set** isn't enough. The infrastructure is strategy-agnostic: a new rule set plugs into `strategy/rules.py` and the backtester tests it unchanged.
- Recommended next inputs, in order:
  1. **AFS's real rules** and 2 or 3 example good trades (SoW A1, A2): the SoW explicitly expects client-defined rules.
  2. If AFS has none: agree with AFS to research a **different strategy family**, for example trend-following breakouts or momentum on H4/D1, which have a better documented record in FX than pullback entries. Same walk-forward and hold-out discipline.
- **No demo trading of the current rules for profit.** A single 0.01-lot demo order can still be used to test the execution path end to end.

---

## 2026-11-10: Session 7 (Phases 5 to 8 built; strategy research running)

### Done
- **Research setup**:
  - New strategy options (all off by default): trend-strength filter (`strategy.min_trend_slope_atr`, EMA200 move in ATR over `trend_slope_bars`) and an entry window in UTC hours (`risk.session.entry_utc_start/end`).
  - **Conservative costs**: MT5 bar spreads are minimums (0 on 21% to 50% of bars), so the backtest spread floor is now 5 points (0.5 pip), 20 points for gold (`backtest.spread_floor_points`). Earlier backtests used a 1-point floor and were slightly optimistic.
  - History for 9 instruments (EURUSD, GBPUSD, USDJPY, AUDUSD, USDCAD, NZDUSD, USDCHF, EURJPY, XAUUSD) on M15/H1/H4/D1 from 2022.
  - `scripts/research_sweep.py`: 3 timeframe families x 16 settings, in-sample only, below-normal priority, resumable. The PC has only about 0.9 GB of free RAM, so 6 workers for H1/H4 families and 2 for M15.
- **Found: XAUUSD `tick_value` is wrong on MetaQuotes-Demo** (0.1 reported, 1.0 real per `order_calc_profit`). Sizing from it would have put on 10x the intended risk on gold. Live sizing now always uses `order_calc_profit` (regression test included).
- **Phase 5, news and AI** (`news/rss.py`, `news/sentiment.py`, `news/service.py`):
  - ForexFactory calendar: refresh at most every 30 to 60 min, stored in the DB, and each week saved to `data/news_history/` so future backtests use the real calendar.
  - RSS: fetch, de-duplicate across feeds (hash of the normalised title), currency tagging ("US"/"UK" matched in capitals only, so "join us" is not USD).
  - DeepSeek sentiment every 15 min from the newest 40 headlines of the last 6 h, cost logged.
  - Sentiment filter: confidence-weighted pair sentiment; strong against the trade = skip, moderate = half; scores below confidence 0.4 or older than 2 h are ignored. New `news.sentiment` config.
  - `scripts/news_once.py` live check.
- **Phase 6, execution** (`trading/executor.py`, `core/pipeline.py`, `trading/live_manager.py`):
  - Executor: refuses a live account when settings say demo, checks the kill switch before every send, refuses orders without SL/TP, uses the broker's filling mode (FOK here), runs `order_check` before `order_send`, retries requotes, explains retcodes (for example "Algo Trading is switched off"), and audits every order.
  - Live pipeline mirrors the backtest step by step and records every candidate in `signals` with its outcome. Modes: paper (no order), semi_auto (approval card, expires after 5 min, price re-checked on approval), auto. An AI outage falls back to an approval card even in auto.
  - Live manager: breakeven / trailing / time / Supertrend exits through the shared management code, and broker-closed trades synced from deal history (real P/L incl. commission and swap, exit reason from the deal).
- **Phase 1 remainder** (`core/orchestrator.py`, `main.py`): loops for bars (10 s), kill flag (2 s), sync (30 s), equity (5 min), panel (3 s), jumps (2 s), health (30 s) and news, each isolated so one error can't stop the others. Stop All closes everything. Run with `python -m fxbot.main --mode paper|semi_auto|auto`.
- **Phase 7, Telegram** (`telegram/bot.py`, `telegram/logic.py`):
  - Commands: /status /positions /pnl /signals /news /stopall /resetkill /pause /resume /mode /settings /set /buy /sell /close /report /help.
  - Approval buttons (Approve / Approve half / Reject) and a daily report at 22:00 IST.
  - Only allowed chat ids get a response; every command is audited; risky actions need a 60 s confirm.
  - /set uses a whitelist, is validated against the hard limits, and is saved to `data/runtime_overrides.json` (re-validated at startup).
  - Manual trades: SL beyond the last swing (min 1.5 ATR), TP 2R, all risk limits still apply.
- **Phase 8, panel and fail-safes**:
  - `mql5/FxBotPanel.mq5`: display only, never trades. **Compiled with 0 errors / 0 warnings** and installed in the terminal's `MQL5\Experts\fxbot`. It shows status, positions, the last signal per pair, news and sentiment, shows BOT OFFLINE when the status is older than 60 s, has a STOP ALL button with a Yes/No prompt, and exports MT5's EMA/ATR/MACD for the cross-check.
  - Jump detector (3x ATR within 60 s by default; actions alert / tighten / close_all).
  - Watchdog (MT5 connection, price freshness; pauses and auto-resumes).
  - `scripts/deadman.py` (separate heartbeat check that alerts on Telegram; scheduler command in its docstring, not installed).

### Tested
- `pytest`: **120 passed** (44 new). A fake MT5 gateway covers sizing (incl. gold), the live-account refusal, kill switch, missing SL, requote retry, Algo-Trading-off hint, and every pipeline mode: paper, auto, semi-auto approve / reject / expire, AI outage, Jev skip and half, kill switch and weekend blocks. Also live-manager breakeven plus broker-close sync, the news parser, tagging and dedupe, the sentiment filter, Telegram settings validation and overrides, P/L text, manual levels, the stranger guard, the jump detector, health checks and the status-file format.
- **Live on the demo terminal (paper mode, no orders possible)**:
  - `news_once.py`: 29 relevant events this week (US Core CPI 13:30 UTC today), 109 headlines from 6 feeds with 0 errors, sensible DeepSeek sentiment (XAU -0.55 "gold slides as Fed hike bets…", EUR +0.35 "ECB's Lane says prudent to hike…"), $0.0024 per call (about $7 a month at 15-min refresh).
  - `smoke_live.py`: the 10:15 UTC M15 close was detected within 7 s and evaluated for all 3 pairs, with reasons logged ("pullback broke 0.786", "no clear trend").
  - With `--telegram`: start and stop messages sent, no send errors.
  - Panel status file written with live data; `deadman.py` reads the heartbeat (27 s, ok).

### Bugs found and fixed
- `build_prompt` kept the oldest headlines instead of the newest (feeds list newest first). Found by a unit test.
- Headline dedupe only looked at the last 3 days, so an old Fed press release hit the unique constraint. Found by the live smoke run; the loop isolation kept the bot running; regression test added.
- The loss-streak cooldown compared server time with UTC (2 to 3 h off). Now both are UTC.
- News loops repeated the startup refresh (an extra LLM call on every start).
- The jump event duration was calculated after the window was cleared (always 0 s).

### Next
1. Strategy research results (running in the background), then one out-of-sample run of the winner.
2. With the Algo Trading button on: a single 0.01-lot demo order end to end (open, breakeven or close, sync), then Phase 9 demo trading, **only with a strategy that passes out-of-sample**.

---

## 2026-11-10: Session 6 (Smart App Control fix)

### Problem
- After Phase 4, imports started failing with "An Application Control policy has blocked this file" for **pandas, SQLAlchemy and pydantic_core** (numpy, MetaTrader5, httpx and python-telegram-bot still loaded). The blocked DLLs changed between runs, and a restart didn't help.
- Cause: **Windows Smart App Control in enforcement mode** (`HKLM\SYSTEM\CurrentControlSet\Control\CI\Policy\VerifiedAndReputablePolicyState = 1`, Code Integrity events 3033/3077). It only allows unsigned DLLs with a known cloud reputation. Brand-new wheels (pandas 3.1.1, SQLAlchemy 2.1.8, pydantic-core 2.50.4 for Python 3.14) don't have one yet. Nishit can't turn Smart App Control off on this PC.

### Fix (no security setting changed)
- Pinned the compiled packages to mature, widely installed releases that Smart App Control allows: **pandas 2.3.3, numpy 2.3.5, pydantic 2.12.5, SQLAlchemy 2.0.x (resolved 2.0.57)**. The pins and the reason are in `pyproject.toml`.
- Tested first in a throwaway venv, then rebuilt `.venv`.
- Re-downloaded `data/history/` (the old pickles were written by pandas 3 with pyarrow-backed strings and can't be read by pandas 2.3).

### Tested
- All imports OK. `pytest`: **76 passed, 0 warnings**. Smoke backtest (2026-05 to now) runs.

### Notes
- Before raising any of these pins, test the new version under Smart App Control first. The same applies on the VPS if it ever runs Windows 11 instead of Windows Server.

---

## 2026-11-10: Session 5 (Phase 4: backtesting engine and results)

### Done
- **Server clock**: MetaQuotes-Demo is **New York time + 7 h** (UTC+2 winter, UTC+3 US summer). Verified: every weekly open in 2025 and 2026 is Monday 00:00 server time, including the weeks when US and EU daylight saving disagree. `timeutil.py` converts between server time and UTC.
- **News calendar** (`news/calendar.py`): blackout windows by currency, an "always avoid" keyword list, the next-event lookup, and the ForexFactory parser. The same code serves live trading and backtests.
- **Historical news** (`news/history.py`): no free full archive exists, so backtests use approximate NFP (first Friday, 08:30 NY) and FOMC (scheduled dates, 14:00 NY) events plus saved ForexFactory exports. Reports label this as approximate. FOMC dates were written from memory and still need checking against federalreserve.gov.
- **Shared trade management** (`trading/management.py`): intrabar SL/TP (SL first if both are hit, gaps fill at the open, buys exit at bid and sells at ask), breakeven, trailing, time exit, Supertrend-flip exit. Phase 6 will reuse it live.
- **Jev snapshot builder** (`ai/snapshot.py`), shared by live trading and backtests.
- **History**: `scripts/fetch_history.py` pulls yearly chunks (one big request fails past the terminal's 100k-bar limit) into `data/history/`. **Pickle instead of parquet**, because Windows Application Control blocks pyarrow's parquet DLL on this PC. pyarrow was removed from the dependencies. Data: 95.7k M15 and 23.9k H1 bars per pair, 2023-01-02 to 2026-11-09.
- **Backtester** (`backtest/engine.py`):
  - Simulates the whole portfolio bar by bar across all pairs.
  - Uses the live rules, verification, limits, sizing and management code.
  - Fills at the next bar open with spread and slippage; one decision per setup (`leg_id`); daily-loss pause; kill switch.
  - Research mode (`--no-kill-switch`) keeps trading and records when the switch would have fired.
  - An exact vectorised pre-filter keeps a 4-year, 3-pair run to about 2 to 3 minutes.
- **Jev replay** (`backtest/jev_replay.py`): two passes, prefetches 8 calls in parallel, caches to `data/jev_cache.jsonl`.
- **Metrics and report** (`backtest/metrics.py`, `report.py`): win rate, profit factor, expectancy, drawdown, Sharpe, in-sample vs out-of-sample, breakdowns by pair / direction / session / exit / year / gate, the signal funnel, and a self-contained HTML report with an SVG equity curve, plus a CSV of trades.
- **Scripts**: `run_backtest.py` (with `--compare`, `--jev`, `--no-news`, `--no-kill-switch`, `--set key=value`) and `sweep_backtest.py` (parallel in-sample grid with a selection rule fixed before running).
- Stop parameters moved into config: `strategy.sl_atr_buffer`, `strategy.min_sl_atr`.

### Tested
- `pytest`: **76 passed** (15 new):
  - Server time in winter, summer and the mismatch weeks.
  - Blackout edges, ForexFactory time zones, NFP and FOMC generation.
  - SL-first, gap and ask-side exits, breakeven labelling, time and Supertrend exits, trailing.
  - Metrics.
  - An end-to-end engine run checking the balance identity, no overlapping trades and risk within budget.
- `ruff`: clean.

### Results (all on demo history, 3 pairs, 1% risk, costs: real bar spread + 2 pts slippage, no commission, swap not modelled)

1. **Baseline defaults**, 2023-01 to 2026-11, research mode: 1,014 trades, win 35.5%, profit factor 0.74, -0.18R per trade, -83%. With the kill switch enforced, it fires after the first 14 trades (Feb 2023).
   - Main cause: stops far too tight. The median stop was 10.7 pips, and 604 of 1,014 trades hit SL after a median of 45 minutes.
   - Take-profit hits average +2.28R, so the entries aren't random, but they're stopped out by noise first.
2. **In-sample sweep** (2023-01 to 2025-09, 96 settings: stop width, buffer, rule score, TP extension, breakeven, Supertrend exit): **no setting was profitable.** The best had expectancy -0.025R, PF 0.95, 45% drawdown. Consistent patterns: score 1.0 (all 3 safety checks) beats 0.8, and TP 1.618 beats 1.272. Full table in `reports/sweep_insample.csv`.
   - Selected by the pre-registered rule: min stop 1.0 ATR, buffer 0.3, score 1.0, TP 1.618, no breakeven, no Supertrend exit.
3. **Out-of-sample** (2025-09 to 2026-11, never seen by the sweep): 226 trades, win 31.4%, PF 0.98, -2.6%, max drawdown 23%. Consistent with in-sample, so not overfit, and still no edge.
4. **Rules vs news filter vs Jev** (selected settings, full period, research mode):

   | Variant | Trades | Win | PF | Return | Max DD |
   |---|---|---|---|---|---|
   | Rules only | 761 | 29.0% | 0.95 | -25.5% | 59.3% |
   | + news filter | 756 | 29.2% | 0.96 | -21.6% | 58.0% |
   | + news + Jev | 725 | 29.2% | 0.97 | -8.1% | 32.5% |

   - Jev was asked 760 times (all served by `typesafe/jev-1.14-20261014`, 0 errors, $0.027 total). It answered **727 half size, 33 skip, 0 full size**.
   - The smaller loss comes from **half sizing, not better selection**: the win rate is unchanged.
   - Jev's confidence sits in a narrow 4.5 to 6.7 band. Its most confident quarter did worst (-0.13R). P(take) shows at best a weak tilt (top quarter +0.05R, bottom -0.02R).
   - It rated news risk "low" 758 of 760 times (no historical sentiment).

### Findings and decisions
- **The SoW strategy as I specified it (EMA + Fibonacci pullback, M15 entry, H1 trend) has no edge on EURUSD, GBPUSD and USDJPY over 3.85 years.** Costs aren't the reason: they are about 0.03 to 0.05R per trade, and the edge before costs is about zero.
- **Jev adds no measurable selection skill** on these inputs. It sees the same numbers as the rules, so it has nothing extra to judge with. Its value may show live, when real sentiment and news context are in the snapshot, but that is unproven.
- The Jev confidence thresholds (skip below 4, half below 7) never allow full size with Jev's actual score range. They need recalibrating against real outcomes before demo.
- **The infrastructure is working as intended**: the backtest found the problem before any money was at risk, which is the point of the staged rollout in the SoW.
- These are my default rules. The SoW asks AFS for their own rules and example trades (questions A1, A2, B5 to B9); those are now the most important missing input.

### Next (pending Nishit's decision)
- Options: research other strategy structures (higher timeframes, session filters, other pairs) on the same engine; get AFS's real rules; and/or carry on with Phases 5 to 8, which are needed whatever the strategy, keeping strategies pluggable.

---

## 2026-11-09: Session 4 (news LLM switched to DeepSeek V4.1 Flash)

### Done
- At Nishit's request, `ai.llm_model` changed from `google/gemini-2.5-flash` to **`deepseek/deepseek-v4.1-flash-1017`**. I used the pinned dated version rather than the `deepseek/deepseek-v4.1-flash` alias so results don't shift when the alias moves. It is also the cheaper of the two (input $0.006/M, output $0.50/M). Both support `response_format` / structured outputs.

### Tested
- `spike_openrouter.py`: valid `SentimentReport`, served by `deepseek/deepseek-v4.1-flash-1017`, 4.5 s, $0.00048 per call (about $0.05 per day at one call every 15 min). Jev results unchanged.
- Compared with Gemini, DeepSeek scores are more conservative and more nuanced (USD -0.30 vs -0.70; it noted that the higher US PCE partly offsets the dovish news). It also returns currencies without headlines at confidence 0.10.

### Findings and decisions
- Phase 5 sentiment filter: ignore entries below a minimum confidence (for example 0.4) and weight the score by confidence, so currencies with no news can't block trades.

---

## 2026-11-09: Session 3 (Phase 3: strategy rules and risk engine)

### Done
- **Rule engine** (`strategy/rules.py`, `strategy/signal.py`): EMA + Fibonacci primary rules and three safety checks, as specified in the module docstring.
  - Trend: on H1, close vs EMA200 plus EMA21/50 stacking.
  - Fibonacci: latest completed leg of at least 1.5 ATR, pullback into the 0.382 to 0.618 zone (plus 0.06 tolerance), invalidated past 0.786, leg at most 40 bars old.
  - Trigger: a candle in the trend direction that closes beyond EMA21.
  - Safety checks: Supertrend, MACD histogram, volume ratio.
  - Score: 0.4 for the primary rules + 0.2 per safety check. Default `min_rule_score` raised to **0.8**, so at least 2 of 3 safety checks must pass.
  - SL: beyond the pullback extreme + 0.3 ATR (minimum 0.5 ATR).
  - TP: the 1.272 extension, pulled in before a strong opposing S/R level.
  - Every signal carries plain-English reasons, a checks dict and context numbers (for verification and the Jev snapshot), plus a `leg_id` so one setup gets one decision.
  - Rejections return the first failing reason (for Telegram `/signals`).
- **No-lookahead alignment** (`strategy/alignment.py`): an M15 bar only sees H1 bars that had closed by its close.
- **Sizing** (`risk/sizing.py`): lots from risk %, SL distance and tick value, always rounded down; 0 lots (skip) if the minimum lot would exceed the budget; half-size factor for Jev; price-based tick value for backtests.
- **Account limits** (`risk/limits.py`):
  - Total drawdown (from peak or initial equity) engages the kill switch. Daily loss pauses until tomorrow.
  - Caps: trades per day, open positions, one position per symbol, per-currency exposure.
  - Loss-streak cooldown.
  - Session blocks in server time: rollover 23:45 to 00:30, Friday after 20:00, Monday before 01:00, weekend. New `risk.session` config section.
- **Verification** (`risk/verification.py`): spread, broker stops level, minimum R:R, at least 1R of room to opposing S/R and to an opposing trend line, aligned trend line not broken, news blackout hook.
- `scripts/scan_signals.py`: read-only run of rules + verification over demo history.

### Tested
- `pytest`: **61 passed** (27 new). Covers:
  - Sizing for EURUSD and USDJPY using the demo account's real tick values.
  - The min-lot rule and every limit and session block.
  - Every verification branch, long and short.
  - Synthetic long and short setups that must fire, plus reject cases: no trend, broken 0.786, shallow pullback, no trigger, low score, short history.
  - No lookahead in the trend alignment.
- `ruff`: clean.
- `scan_signals.py --bars 4000` on demo history (55 days, 3,800 M15 bars per pair):

  | Pair | Rule signals | Passed verification | Per week |
  |---|---|---|---|
  | EURUSD | 220 | 37 | 4.7 |
  | GBPUSD | 198 | 20 | 2.5 |
  | USDJPY | 177 | 22 | 2.8 |

  The most common rejects are "pullback broke 0.786", "not in zone" and "no clear trend", as expected for a pullback strategy. Verification removes about 85% of rule signals, mostly for opposing S/R or a trend line within 1R. Sizing at 1% risk on 100k gives about $999 risk per trade (5 to 13 lots, because stops are tight at 13 to 19 pips).

### Findings and decisions
- The same setup can fire on consecutive bars (for example GBPUSD 17:30 and 17:45 on 6 Nov). Added `leg_id` so the orchestrator makes one decision per leg.
- About 10 verified setups per week across 3 pairs, before Jev and news filters. That fits the default of at most 5 trades per day.
- These numbers are signal counts only. Whether the signals are profitable is answered by the Phase 4 backtest.

### Next
1. Phase 4: backtesting engine (reuses rules, verification, sizing and trade management), cost model, metrics, walk-forward, HTML report.
2. Phase 1 remainder: orchestrator and scheduler (wired to the Phase 3 pipeline).

---

## 2026-11-09: Session 2 (credentials in, Phase 0 spikes run, real Jev integrated, git)

### Done
- **MT5 demo connected**: account 5058613840 on MetaQuotes-Demo, DEMO, 100,000 USD, leverage 1:100, build 6314. Broker allows trading and API trading. Algo Trading button is currently off. Server time is UTC+2. All 3 pairs: 1000 H1 and M15 bars each, spreads 1 to 3 points, stops level 0, filling mode FOK only (`filling=1`), USDJPY tick value 0.633 USD.
- **Telegram**: bot @fxait_bot sends to the allowed chat id.
- **Jev, real**: the user pointed to the OpenRouter Jev guide. Real Jev runs on OpenRouter's **Decisions API** (`POST /api/alpha/decisions`), not chat completions. New `ai/jev.py` (httpx client, choice / noul / score question builders, typed answers, documented retry rules) and `ai/jev_gate.py` (4 questions: decision, confidence score, trend alignment, news risk; policy maps answers to full / half / skip using `ai.confidence` thresholds; Jev can only shrink or block). Model pinned to `typesafe/jev-1.14`.
- `ai/schemas.py`: removed the old LLM-style `TradeVerdict`, kept `SentimentReport` for the news LLM.
- `check_mt5.py`: broker trading permission and the terminal Algo Trading button are now reported separately (they were combined, which looked like "trading not allowed").
- **Git**: repo initialised on `main`, `.gitattributes` for line endings. `.env`, `data/`, `logs/`, `.venv` ignored (verified with `git check-ignore`). First commit made.

### Tested
- `check_mt5.py`: RESULT OK.
- `spike_openrouter.py` round 1 with `typesafe/jev-router` (chat completions): **not Jev**. 9 calls served by `deepseek/deepseek-v4.1-flash-1017` and `google/gemini-3.8-flash`, 5 to 10 s each, self-contradicting output ("take" with confidence 0). Rejected.
- `spike_openrouter.py` round 2 with the Decisions API: all 9 calls served by `typesafe/jev-1.14-20261014` (provider TypeSafe), about 0.5 s, $0.000034 each, consistent across repeats:
  - strong aligned long: full size, confidence 7.7, P(take) 0.91, trend aligned 0.88, news low
  - weak counter-trend: skip, confidence 3.5, trend aligned 0.12, news high
  - news-heavy (35 min to event): Jev said take_half (0.85) but news risk high, so policy skips
- News LLM `google/gemini-2.5-flash`: valid typed sentiment for USD / EUR / GBP / JPY, about 2.4 s, $0.0008 per call. Kept as `ai.llm_model`.
- `pytest`: **34 passed** (9 new Jev tests: response parsing from the recorded shape, every policy branch, question format, retry rules, final-error handling). `ruff`: clean.

### Findings and decisions
- Jev cost is negligible (about $0.03 per 1,000 trade evaluations). The news LLM is the main AI cost: about $0.08 per day at one call every 15 minutes.
- Indicator cross-check against MT5 built-ins needs an MQL5 script that exports iMA / iATR / iMACD values, so it moves to Phase 8 with the other MQL5 work.

### Next
1. Phase 1 remainder: orchestrator skeleton, scheduler, bar-close pipeline on the demo feed, graceful shutdown.
2. Phase 3: strategy rules (EMA + Fibonacci primary, safety checks) and the risk engine (sizing with real tick values, limits, verification).

---

## 2026-11-09: Session 1 (Phase 0 start, Phase 1 foundation, Phase 2 indicators)

### Done
- **Environment**: uv venv `.venv` on Python 3.14.3. `MetaTrader5` 5.0.6231 has a cp314 wheel, so no downgrade needed. All dependencies installed, package installed editable (`uv pip install -e ".[dev]"`).
- **MT5 terminal** found at `C:\Program Files\MetaTrader 5\terminal64.exe`. `mt5.initialize()` launches it but returns `(-6, 'Terminal: Authorization failed')`: no demo account is logged in yet.
- **Project scaffold**: `pyproject.toml`, `.gitignore`, `.env.example`, `config/settings.yaml` (defaults from PLAN 5.2), `config/hard_limits.yaml`.
- **Config** (`src/fxbot/config.py`): typed pydantic models for every section, `.env` secrets, hard-limit check, and a live guard (`account_type: live` refused unless `allow_live: true` is set by hand).
- **Logging** (`logging_setup.py`): console plus daily-rotating JSON logs in `logs/`.
- **Database** (`storage/`): SQLite (WAL) with all PLAN section 6 tables: signals, ai_verdicts, trades, orders, news_events, headlines, equity_snapshots, state, audit_log.
- **Run state** (`core/state.py`): kill switch persisted in the DB and mirrored to a flag file (survives restarts; a flag file written by the future MT5 panel engages it), pause / resume, per-symbol pause with expiry, every change written to `audit_log`.
- **MT5 gateway** (`mt5/gateway.py`): all MetaTrader5 calls on one worker thread, async `call()` and sync `call_sync()`, auto-reconnect with backoff, account summary (demo flag, trading and API-trading permissions).
- **Market data** (`mt5/market_data.py`): closed bars as DataFrames, symbol specs (tick value, volume step, stops level, filling modes), server-time offset estimate, bar-close tracker.
- **OpenRouter client** (`ai/openrouter.py`): one OpenAI-compatible client for both the LLM and Jev, strict JSON-schema outputs parsed into pydantic models, records served model, latency and cost. Schemas in `ai/schemas.py` (`TradeVerdict`, `SentimentReport`).
- **Indicator engine** (`indicators/`): EMA, SMA, Wilder RMA, true range, ATR (SMA as in MT5, or Wilder), MACD (EMA or SMA signal, the MT5 iMACD style), crossovers, Supertrend, volume ratio / trend / OBV, fractal swing points (no lookahead), Fibonacci retracements and extensions from the latest leg, trend lines through swing points (touches, piercing, break), S/R level clustering, `add_indicators()` helper.
- **Phase 0 scripts**: `scripts/check_mt5.py` (read-only connection, account, permission and symbol check), `scripts/spike_openrouter.py` (Jev + LLM typed-output test), `scripts/spike_news.py`, `scripts/telegram_test.py`.

### Tested
- `pytest`: **25 passed**. Golden-value tests for every indicator, a no-lookahead test (values at bar i unchanged when later bars are added), config hard limits, live guard, kill-switch persistence across restart, flag-file kill switch, pause and symbol pause.
- `ruff check`: clean.
- `spike_news.py` (live): ForexFactory weekly JSON works (101 events this week, 5 high impact incl. USD CPI on 10 Nov, timezone-aware dates, an extra `Holiday` impact type to handle). RSS: 6 working feeds saved to `settings.yaml`. Dropped: forexlive.com (same feed as investinglive.com), Dow Jones MarketPulse (stale, last item July 2025), DailyFX (empty).
- `spike_openrouter.py` (models list only, no key yet): OpenRouter lists exactly one Jev model, `typesafe/jev-router` (1M context, variable pricing, supports `response_format` / `structured_outputs`). Now set as `ai.jev_model`.
- `check_mt5.py`: fails cleanly with the authorization error until demo credentials are provided.

### Findings and decisions
- **Jev on OpenRouter is a router** (`typesafe/jev-router`, priced at whichever model serves the request). The spike prints the served model for every call so we can confirm Jev itself answers. If it routes to a general LLM instead, we fall back to the direct TypeSafe API behind the same interface (PLAN Phase 0).
- Fixed a trend-line bug found by tests: touches on the line's backward extension were not counted.
- Project root is this workspace folder (PLAN's `fx-ai-trader/` tree maps onto it).
- No git repository yet. I won't commit unless you ask.

### Next
1. As soon as credentials are in `.env`: run `check_mt5.py`, `spike_openrouter.py`, `telegram_test.py` and log the results here.
2. Phase 2 exit check: compare our EMA / ATR / MACD with MT5 built-in values on the same demo bars.
3. Phase 1 remainder: orchestrator skeleton, scheduler, bar-close pipeline, graceful shutdown, 24 h demo soak.
4. Phase 3: strategy rules (EMA + Fibonacci) and the risk engine.
