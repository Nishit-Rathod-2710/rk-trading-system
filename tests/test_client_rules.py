"""Client precaution rules of 2 Dec 2026: EMA 9 / 36 / 200 + MACD + RSI checks, at most 3 trades a day, 5% daily loss
limit (also as a budget for open risk), 2 losses in a row stop the day, profit lock then trailing stop, entry at the
retest, Telegram message on every trade, 5 losses in a week pause until next week."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest
from conftest import real_load_settings
from test_control import make_control
from test_live import NOW, env  # noqa: F401  (fixture)

from fxbot.config import LondonCfg, RetestCfg, RiskCfg, StrategyCfg, TradeMgmtCfg
from fxbot.indicators import add_indicators
from fxbot.indicators.core import rsi
from fxbot.risk.limits import AccountState, OpenPosition, check_account, check_new_trade, remaining_risk_pct
from fxbot.storage.models import Trade
from fxbot.strategy import filters
from fxbot.strategy import research_rules as rr
from fxbot.strategy import retest as rt
from fxbot.strategy.s5_rules import S5Params, s5_columns
from fxbot.strategy.signal import CandidateSignal, RuleResult
from fxbot.trading.management import Bar, Position, apply_decision_sl, on_bar_close


# Real config ---------------------------------------------------------------------------------------------------------
def test_real_config_matches_the_client_rules():
    s, h = real_load_settings()
    r, st, tm = s.risk, s.strategy, s.trade_management
    assert (st.ema.fast, st.ema.slow, st.ema.trend) == (9, 36, 200)
    assert st.filters.enabled and st.filters.ema and st.filters.macd
    assert (st.filters.rsi.period, st.filters.rsi.buy_min, st.filters.rsi.buy_max) == (14, 50, 70)
    assert (st.macd.fast, st.macd.slow, st.macd.signal) == (12, 26, 9)
    assert st.retest.enabled and (st.retest.max_bars, st.retest.touch_atr) == (8, 0.3)
    assert r.max_trades_per_day == 8  # point 1 (raised from 3 on 11 Dec 2026)
    assert r.max_daily_loss_pct == 5.0 and r.max_total_open_risk_pct <= 5.0  # point 2
    assert r.risk_per_trade_pct == 2.0 and s.ai.max_risk_pct == 2.5 and st.crossover.risk_pct is None
    assert r.max_losses_in_row_per_day == 3  # point 3 (raised from 2 on 11 Dec 2026)
    assert tm.lock_profit.enabled and (tm.lock_profit.at_r, tm.lock_profit.lock_r) == (1.0, 0.2)  # point 4
    assert tm.live_trail.enabled  # 29 Dec 2026: the live trailing stop replaced the 2.5 ATR one
    assert r.max_losses_per_week == 8  # point 7 (raised from 5 on 11 Dec 2026)
    # The loss-stop rules are still hard ceilings; the other ceilings were removed on 11 Dec 2026.
    assert (h.max_losses_in_row_per_day_max, h.max_losses_per_week_max) == (3, 8)
    assert h.max_daily_loss_pct_max is None and h.max_trades_per_day_max is None and h.risk_per_trade_pct_max is None


def test_loss_rules_may_not_be_switched_off_or_loosened():
    from fxbot.config import LimitViolation, check_hard_limits

    s, h = real_load_settings()
    for key, bad in (("max_losses_in_row_per_day", None), ("max_losses_in_row_per_day", 4),
                     ("max_losses_per_week", 9), ("max_losses_per_week", None)):
        t = s.model_copy(deep=True)
        setattr(t.risk, key, bad)
        with pytest.raises(LimitViolation):
            check_hard_limits(t, h)


# Indicators ----------------------------------------------------------------------------------------------------------
def test_rsi_is_wilder_and_bounded():
    assert rsi(pd.Series(np.arange(40.0))).iloc[-1] == 100.0
    assert rsi(pd.Series(np.arange(40.0, 0, -1))).iloc[-1] == pytest.approx(0.0)
    r = rsi(pd.Series(100 + np.cumsum(np.random.default_rng(3).normal(size=400))))
    assert r.iloc[:14].isna().all() and r.iloc[14:].between(0, 100).all()
    cfg = StrategyCfg()
    df = pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": np.linspace(1, 2, 60), "tick_volume": 1},
                      index=pd.date_range("2026-01-01", periods=60, freq="15min"))
    assert "rsi" in add_indicators(df, cfg).columns


def _frames(close=4000.0, fast=3990.0, slow=3980.0, trend=3900.0, hist=0.5, r=60.0):
    t = pd.DataFrame({"close": [close], "ema_fast": [fast], "ema_slow": [slow], "ema_trend": [trend]})
    e = pd.DataFrame({"macd_hist": [hist], "rsi": [r]})
    return t, e


def _cfg() -> StrategyCfg:
    cfg = StrategyCfg()
    cfg.filters.enabled = True
    cfg.ema.fast, cfg.ema.slow = 9, 36
    return cfg


@pytest.mark.parametrize("kw,ok", [
    ({}, True),
    ({"close": 3890.0}, False),  # below EMA 200
    ({"fast": 3970.0}, False),  # EMA 9 below EMA 36
    ({"hist": -0.1}, False),  # MACD against
    ({"r": 72.0}, False),  # overbought
    ({"r": 48.0}, False),  # no upward momentum
    ({"r": 70.0}, True), ({"r": 50.0}, True),  # band edges
])
def test_buy_needs_all_indicators(kw, ok):
    t, e = _frames(**kw)
    why, notes = filters.check("buy", t, e, _cfg())
    assert (why is None) == ok, why
    if ok:
        assert len(notes) == 3 and "EMA9 above EMA36" in notes[0]


def test_sell_is_the_mirror_image():
    t, e = _frames(close=3800, fast=3810, slow=3820, trend=3900, hist=-0.4, r=40)
    assert filters.check("sell", t, e, _cfg())[0] is None
    t, e = _frames(close=3800, fast=3810, slow=3820, trend=3900, hist=-0.4, r=28)  # oversold: no sell
    assert "RSI" in filters.check("sell", t, e, _cfg())[0]
    t, e = _frames()  # an uptrend: no sell
    assert "no downtrend" in filters.check("sell", t, e, _cfg())[0]


def test_filters_off_and_signal_reasons():
    t, e = _frames(r=90)
    cfg = _cfg()
    cfg.filters.enabled = False
    assert filters.check("buy", t, e, cfg) == (None, [])
    sig = CandidateSignal(symbol="XAUUSD", timeframe="M15", direction="buy", bar_time=pd.Timestamp("2026-01-06"),
                          entry=4000, sl=3990, tp=4025, atr=8, rule_score=1.0, reasons=["x"], checks={}, context={})
    t, e = _frames()
    res = filters.apply_result(RuleResult(sig), t, e, _cfg())
    assert res.signal is sig and sig.reasons[-1].startswith("Indicators OK") and sig.checks["indicators"]
    t, e = _frames(hist=-1)
    assert filters.apply_result(RuleResult(sig), t, e, _cfg()).signal is None


# Retest entries ------------------------------------------------------------------------------------------------------
def _bars(rows):
    """rows: (open, high, low, close); ATR 10 everywhere."""
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close"], dtype=float)
    df["atr"] = 10.0
    return df


def _masks(rows, raw_at=0, side=1, level=100.0, p=RetestCfg(enabled=True, max_bars=8, touch_atr=0.3)):  # noqa: B008
    e = _bars(rows)
    n = len(e)
    raw_l, raw_s = np.zeros(n, bool), np.zeros(n, bool)
    (raw_l if side == 1 else raw_s)[raw_at] = True
    lvl = np.full(n, level)
    return rt.retest_masks(e, raw_l, raw_s, lvl, lvl, p)


def test_retest_buy_enters_on_the_first_bullish_close_back_above_the_level():
    rows = [(98, 106, 97, 105),  # breakout bar (raw signal): no entry here
            (105, 110, 104, 109),  # runs away, no touch
            (109, 109, 101, 102),  # touches 100 + 3 but closes red: not yet
            (102, 104, 99, 103)]  # touches and closes green above 100: entry
    lg, sh, src = _masks(rows)
    assert lg.tolist() == [False, False, False, True] and not sh.any() and src[3] == 0


def test_retest_setup_fails_expires_and_is_entered_once():
    failed = [(98, 106, 97, 105), (105, 105, 95, 96), (96, 104, 95, 103)]  # closes 4 below the level: failed
    assert not _masks(failed)[0].any()
    late = [(98, 106, 97, 105)] + [(108, 112, 107, 110)] * 8 + [(110, 110, 100, 104)]  # 9 bars later: expired
    assert not _masks(late)[0].any()
    twice = [(98, 106, 97, 105), (102, 104, 99, 103), (102, 104, 99, 103)]
    assert _masks(twice)[0].tolist() == [False, True, False]


def test_retest_sell_mirror():
    rows = [(102, 103, 94, 95), (99, 101, 96, 97)]  # broke below 100, back up to 101 and closed red below 100
    lg, sh, _ = _masks(rows, side=-1)
    assert sh.tolist() == [False, True] and not lg.any()


@pytest.fixture(scope="module")
def london_frame():
    s, _ = real_load_settings()
    rng = np.random.default_rng(5)
    c = 2000 + np.cumsum(rng.normal(0, 0.8, 96 * 30))
    idx = pd.date_range("2025-03-03", periods=len(c), freq="15min", tz="UTC")
    o = np.r_[c[0], c[:-1]]
    df = pd.DataFrame({"open": o, "high": np.maximum(o, c) + 0.4, "low": np.minimum(o, c) - 0.4, "close": c,
                       "tick_volume": 100, "spread": 20}, index=idx)
    return s, rr.london_columns(add_indicators(df, s.strategy))


def test_london_retest_evaluate_matches_the_masks_and_enters_after_the_breakout(london_frame):
    s, e = london_frame
    lc = LondonCfg(trend="none", end_hour=16)
    p = rr.LondonParams(lc.trend, lc.sl, lc.tp_r, lc.end_hour)
    lg, sh, src = rt.london_retest_masks(e, p, s.strategy.retest)
    raw_l, raw_s = rr.london_masks(e, p)
    hits = 0
    for i in range(60, len(e)):
        res = rt.london_retest_evaluate("XAUUSD", e.iloc[:0], e.iloc[: i + 1], s.strategy, "M15", params=p)
        assert (res.signal is not None) == bool(lg[i] or sh[i]), (i, res.reject_reason)
        if res.signal is None:
            continue
        hits += 1
        sig = res.signal
        j = int(src[i])
        assert 0 < i - j <= 8 and (raw_l[j] if sig.direction == "buy" else raw_s[j])  # after the breakout bar
        assert not (raw_l[i] or raw_s[i])  # never on the breakout bar itself
        row = e.iloc[i]
        assert sig.sl == (row["asia_lo"] if sig.direction == "buy" else row["asia_hi"])  # stop at the range
        assert sig.context["retest"] and "Retest" in sig.reasons[1]
    assert hits > 0


def test_crossover_retest_evaluate_matches_the_masks():
    s, _ = real_load_settings()
    rng = np.random.default_rng(8)
    c = 2000 + np.cumsum(rng.normal(0, 3, 1500))
    idx = pd.date_range("2025-03-03", periods=len(c), freq="15min", tz="UTC")
    o = np.r_[c[0], c[:-1]]
    df = pd.DataFrame({"open": o, "high": np.maximum(o, c) + 1, "low": np.minimum(o, c) - 1, "close": c,
                       "tick_volume": 100, "spread": 20}, index=idx)
    e = s5_columns(add_indicators(df, s.strategy))
    trend = add_indicators(df, s.strategy)
    p = S5Params("cross", trend="none", sl_atr=3.0, tp_r=2.5, pair="9/21")
    lg, sh, _ = rt.crossover_retest_masks(e, p, s.strategy.retest)
    hits = 0
    for i in range(300, len(e)):
        res = rt.crossover_retest_evaluate("XAUUSD", trend, e.iloc[: i + 1], s.strategy, "M15", params=p)
        assert (res.signal is not None) == bool(lg[i] or sh[i]), i
        hits += res.signal is not None
    assert hits > 0


# Limits --------------------------------------------------------------------------------------------------------------
CLIENT = RiskCfg(risk_per_trade_pct=2.0, max_daily_loss_pct=5.0, max_total_open_risk_pct=5.0, max_trades_per_day=3,
                 max_losses_in_row_per_day=2, max_losses_per_week=5)
T = datetime(2026, 12, 2, 10, 0)


def _acct(**kw) -> AccountState:
    base = dict(equity=5000, day_start_equity=5000, peak_equity=5000, initial_equity=5000, trades_today=0)
    return AccountState(**(base | kw))


def _new(a: AccountState):
    return check_new_trade(a, "XAUUSD", "XAU", "USD", CLIENT, T, direction="buy", entry=4000, atr=8)


def test_three_trades_a_day():
    assert _new(_acct(trades_today=2)).ok
    lim = _new(_acct(trades_today=3))
    assert not lim.ok and "3 trades today" in lim.reason


def test_two_losses_in_a_row_today_stop_the_day():
    assert _new(_acct(losses_in_row_today=1)).ok
    lim = check_account(_acct(losses_in_row_today=2), CLIENT)
    assert not lim.ok and lim.action == "pause_until_tomorrow" and "in a row today" in lim.reason


def test_five_losses_in_a_week_pause_until_next_week():
    assert _new(_acct(losses_this_week=4)).ok
    lim = check_account(_acct(losses_this_week=5), CLIENT)
    assert not lim.ok and lim.action == "pause_until_next_week" and "needs a review" in lim.reason


def test_daily_loss_limit_and_daily_budget():
    lim = check_account(_acct(equity=4750), CLIENT)  # 5% down today
    assert not lim.ok and lim.action == "pause_until_tomorrow"
    # 2% lost today and one open trade risking 2%: the next trade may only risk the 1% left of the day's 5%.
    a = _acct(equity=4900, open_positions=[OpenPosition("XAUUSD", "buy", "XAU", "USD", 2.0, 3990.0)])
    assert _new(a).ok and remaining_risk_pct(a, CLIENT) == pytest.approx(1.0)
    full = _acct(equity=4850, open_positions=[OpenPosition("XAUUSD", "buy", "XAU", "USD", 2.0, 3990.0)])
    lim = _new(full)
    assert not lim.ok and "no daily loss room" in lim.reason


# Profit lock then trailing stop --------------------------------------------------------------------------------------
def _mgmt() -> TradeMgmtCfg:
    tm = TradeMgmtCfg(breakeven_at_r=1.5, max_trade_duration_hours=12, exit_on_supertrend_flip=False)
    tm.lock_profit.enabled = True
    tm.trailing.enabled, tm.trailing.atr_mult = True, 2.5
    tm.partial.enabled, tm.partial.at_r, tm.partial.fraction = True, 1.5, 0.5
    return tm


def _pos():
    return Position("XAUUSD", "buy", 4000.0, 3990.0, 4025.0, 0.1, datetime(2026, 12, 2, 8, 0), 100.0)


def _bar(close, atr=2.0, minute=0):
    return Bar(datetime(2026, 12, 2, 9, minute), close, close + 0.5, close - 0.5, close, 0.3, 1, atr)


def test_stop_first_moves_above_the_entry_then_trails():
    tm, pos = _mgmt(), _pos()
    now = datetime(2026, 12, 2, 9, 15)
    assert on_bar_close(pos, _bar(4008.0), now, tm).new_sl is None  # +0.8R: nothing yet
    d = on_bar_close(pos, _bar(4010.5), now, tm, be_buffer=0.3)  # +1.05R: lock 0.2R above the entry
    assert d.sl_reason == "lock_profit" and d.new_sl == pytest.approx(4002.3)
    apply_decision_sl(pos, d, now)
    assert pos.breakeven_done and pos.sl > pos.entry
    d = on_bar_close(pos, _bar(4014.0, atr=1.0), now, tm)  # +1.4R: trailing 2.5 ATR behind price
    assert d.sl_reason == "trailing" and d.new_sl == pytest.approx(4011.5)
    apply_decision_sl(pos, d, now)
    d = on_bar_close(pos, _bar(4012.0, atr=1.0), now, tm)  # pulls back: the stop never moves down
    assert d.new_sl is None


def test_jump_straight_to_the_partial_close_still_locks_profit():
    tm, pos = _mgmt(), _pos()
    d = on_bar_close(pos, _bar(4016.0), datetime(2026, 12, 2, 9, 15), tm, be_buffer=0.3)  # +1.6R in one bar
    assert d.partial_fraction == 0.5 and d.new_sl == pytest.approx(4002.3)


def test_lock_off_keeps_the_old_breakeven():
    tm, pos = _mgmt(), _pos()
    tm.lock_profit.enabled = tm.partial.enabled = False
    assert on_bar_close(pos, _bar(4011.0), datetime(2026, 12, 2, 9, 15), tm).new_sl is None
    d = on_bar_close(pos, _bar(4015.5), datetime(2026, 12, 2, 9, 15), tm)
    assert d.sl_reason == "breakeven" and d.new_sl == 4000.0


# Live: loss rules pause at once, alert on Telegram, /resume overrides ------------------------------------------------
def _closed(s, ticket, profit, closed_at):
    s.add(Trade(ticket=ticket, symbol="EURUSD", direction="buy", volume=0.1, entry_price=1.1, sl=1.09, tp=1.12,
                initial_risk=100.0, opened_at=closed_at - timedelta(hours=1), closed_at=closed_at, profit=profit,
                r_multiple=profit / 100, exit_reason="sl" if profit < 0 else "tp"))


async def test_two_losses_today_pause_until_tomorrow_and_resume_overrides(env, tmp_path):  # noqa: F811
    ctl, p, _ = make_control(env, tmp_path)
    p.s.risk.max_losses_in_row_per_day, p.s.risk.max_losses_per_week = 2, 5
    _, db, state = env
    with db.session() as s:
        _closed(s, 1, 50.0, NOW - timedelta(hours=3))
        _closed(s, 2, -100.0, NOW - timedelta(hours=2))
    assert (await p.check_loss_rules(NOW)).ok and not state.paused
    with db.session() as s:
        _closed(s, 3, -100.0, NOW - timedelta(minutes=30))
    lim = await p.check_loss_rules(NOW)
    assert lim.action == "pause_until_tomorrow" and state.paused
    assert state.paused_reason.startswith("loss streak")
    assert any("Paused until tomorrow" in m for _, m in p.notifier.messages)
    out = await p.on_bar_close("EURUSD", NOW)
    assert out.status == "skipped"
    await ctl.resume("telegram:1")  # a person overrides it: the two earlier losses no longer count
    assert not state.paused
    assert (await p.check_loss_rules(NOW)).ok and not state.paused


async def test_next_day_starts_fresh(env, tmp_path):  # noqa: F811
    _, p, _ = make_control(env, tmp_path)
    p.s.risk.max_losses_in_row_per_day = 2
    _, db, state = env
    with db.session() as s:
        _closed(s, 1, -100.0, NOW - timedelta(days=1, hours=2))
        _closed(s, 2, -100.0, NOW - timedelta(days=1, hours=1))
    a = await p.account_state(NOW)
    assert a.losses_in_row_today == 0 and a.losses_this_week == 2  # Mon losses, now Tue
    assert (await p.check_loss_rules(NOW)).ok and not state.paused


async def test_five_losses_this_week_pause_until_monday_with_alert(env, tmp_path):  # noqa: F811
    ctl, p, _ = make_control(env, tmp_path)
    p.s.risk.max_losses_per_week = 5
    _, db, state = env
    now = datetime(2030, 1, 8, 10, 0, tzinfo=UTC)  # a Tuesday in the future: the timed pause is still running
    with db.session() as s:
        _closed(s, 1, -100.0, now - timedelta(days=8))  # last week: does not count
        for i in range(4):
            _closed(s, 10 + i, -100.0, now - timedelta(days=1, hours=4 - i))  # Monday
        _closed(s, 20, 80.0, now - timedelta(hours=2))
    a = await p.account_state(now)
    assert a.losses_this_week == 4 and (await p.check_loss_rules(now)).ok
    with db.session() as s:
        _closed(s, 21, -100.0, now - timedelta(minutes=10))
    lim = await p.check_loss_rules(now)
    assert lim.action == "pause_until_next_week" and state.paused
    # Until Monday 14 Jan 00:00 server time (UTC+2 on MetaQuotes-Demo in winter) = Sunday 22:00 UTC.
    assert state.paused_until == datetime(2030, 1, 13, 22, 0, tzinfo=UTC)
    msg = [m for _, m in p.notifier.messages if "SYSTEM NEEDS IMPROVEMENT" in m]
    assert msg and "5 losing trades this week" in msg[0]
    await ctl.resume("dashboard:nishit")
    assert not state.paused
    p.reset_loss_rules("dashboard:nishit", now)  # what resume stored, at this test's clock
    assert (await p.check_loss_rules(now)).ok and not state.paused


async def test_opened_message_names_the_strategy(env, tmp_path):  # noqa: F811
    _, p, _ = make_control(env, tmp_path)
    out = await p.on_bar_close("EURUSD", NOW)
    assert out.status == "opened", out.reason
    text = next(m for _, m in p.notifier.messages if m.startswith("OPENED EURUSD"))
    assert "Strategy: pullback" in text and "SL " in text and "TP " in text and " lots @ " in text
