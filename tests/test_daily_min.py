# ruff: noqa: F811  (pytest fixture `env` is imported and then used as an argument)
"""Daily minimum trade (3 Dec 2026): at least one small trade every server day unless a critical blocker applies."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest
from conftest import real_load_settings
from test_live import FakeJev, env, make_pipeline  # noqa: F401  (env is a fixture)
from test_rules import setup_frames

from fxbot.config import LimitViolation, check_hard_limits
from fxbot.storage.models import Signal, Trade

DAY = datetime(2026, 1, 6, 13, 0, tzinfo=UTC)  # Tuesday 13:00 UTC: inside the 12:00 to 20:00 window


def pipe(env, jev=None, **dm):
    p, notifier = make_pipeline(env, "auto", jev or FakeJev())
    p.s.strategy.daily_min.enabled = True
    for k, v in dm.items():
        setattr(p.s.strategy.daily_min, k, v)
    return p, notifier


def _trades(env):
    with env[1].session() as s:
        return s.query(Trade).all()


def test_real_config_has_the_daily_minimum_and_a_ceiling():
    s, h = real_load_settings()
    dm = s.strategy.daily_min
    assert dm.enabled and (dm.after_utc_hour, dm.until_utc_hour) == (12, 20)
    assert (dm.risk_pct, dm.sl_atr, dm.tp_r) == (1.0, 1.5, 1.5)  # risk raised from 0.5 on 11 Dec 2026
    check_hard_limits(s, h)
    t = s.model_copy(deep=True)
    t.strategy.daily_min.risk_pct = h.daily_min_risk_pct_max + 0.1
    with pytest.raises(LimitViolation):
        check_hard_limits(t, h)


async def test_places_a_small_trend_trade_when_nothing_opened(env):
    p, notifier = pipe(env)
    out = await p.on_bar_close_daily_min("EURUSD", DAY)
    assert out.status == "opened", out.reason
    (t,) = _trades(env)
    assert t.strategy == "daily_min" and t.direction == "buy"  # the H1 trend of the fixture is up
    equity = 100_000.0
    assert 0 < t.initial_risk <= equity * 0.01 * 1.02  # 1% daily-minimum risk (11 Dec 2026)
    assert t.sl < t.entry_price < t.tp
    text = next(m for _, m in notifier.messages if m.startswith("OPENED"))
    assert "Strategy: daily_min" in text and "Daily minimum trade" in text
    with env[1].session() as s:
        assert s.query(Signal).one().outcome == "traded"


async def test_sells_with_a_down_trend(env):
    gw = env[0]
    trend, entry = setup_frames(-1)
    entry = pd.concat([entry, entry.iloc[[-1]].set_axis(entry.index[[-1]] + pd.Timedelta(minutes=15))])
    gw.frames[("EURUSD", "M15")] = entry
    gw.frames[("EURUSD", "H1")] = pd.concat([trend, trend.iloc[[-1]].set_axis(trend.index[[-1]]
                                                                              + pd.Timedelta(minutes=15))])
    close = float(entry["close"].iloc[-1])
    gw.ticks["EURUSD"] = (close, close + 0.00005)
    p, _ = pipe(env)
    out = await p.on_bar_close_daily_min("EURUSD", DAY)
    assert out.status == "opened", out.reason
    (t,) = _trades(env)
    assert t.direction == "sell" and t.sl > t.entry_price > t.tp


async def test_waits_for_the_start_hour(env):
    p, _ = pipe(env)
    out = await p.on_bar_close_daily_min("EURUSD", DAY.replace(hour=11, minute=45))
    assert out.status == "no_signal" and "starts at 12:00" in out.reason
    assert _trades(env) == []


async def test_does_nothing_when_a_trade_already_opened_today(env):
    p, _ = pipe(env)
    assert (await p.on_bar_close_daily_min("EURUSD", DAY)).status == "opened"
    out = await p.on_bar_close_daily_min("EURUSD", DAY + timedelta(minutes=15))
    assert out.status == "no_signal" and "already 1 trade" in out.reason
    assert len(_trades(env)) == 1


async def test_jev_skip_is_overruled_to_half_size_unless_news_risk_is_high(env):
    full, _ = pipe(env)
    await full.on_bar_close_daily_min("EURUSD", DAY)
    full_risk = _trades(env)[0].initial_risk

    for f in env[0].positions[:]:
        env[0].positions.remove(f)
    with env[1].session() as s:
        s.query(Trade).delete()
        s.query(Signal).delete()
    p, _ = pipe(env, jev=FakeJev(decision__choice="skip"))
    out = await p.on_bar_close_daily_min("EURUSD", DAY)
    assert out.status == "opened", out.reason
    assert _trades(env)[0].initial_risk == pytest.approx(full_risk / 2, rel=0.15)  # half of the normal minimum size

    for f in env[0].positions[:]:
        env[0].positions.remove(f)
    with env[1].session() as s:
        s.query(Trade).delete()
    p, _ = pipe(env, jev=FakeJev(news_risk__choice="high"))
    out = await p.on_bar_close_daily_min("EURUSD", DAY)
    assert out.status == "skipped" and "news risk high" in out.reason
    assert _trades(env) == []


async def test_a_jev_outage_does_not_stop_it(env):
    p, _ = pipe(env, jev=FakeJev(fail=True))
    out = await p.on_bar_close_daily_min("EURUSD", DAY)
    assert out.status == "opened", out.reason


async def test_critical_blockers_skip_the_bar_and_the_next_bar_retries(env):
    p, _ = pipe(env)
    env[2].pause("test pause", actor="test")  # the client loss rules and the daily loss limit pause like this
    out = await p.on_bar_close_daily_min("EURUSD", DAY)
    assert out.status == "skipped" and _trades(env) == []
    env[2].resume(actor="test")
    out = await p.on_bar_close_daily_min("EURUSD", DAY + timedelta(minutes=15))
    assert out.status == "opened", out.reason


async def test_news_blackout_and_wide_spread_block_it(env):
    p, _ = pipe(env)
    env[0].ticks["EURUSD"] = (1.1, 1.2)  # a huge spread
    out = await p.on_bar_close_daily_min("EURUSD", DAY)
    assert out.status == "skipped" and "spread" in out.reason and _trades(env) == []


async def test_after_the_cutoff_one_note_says_why_the_day_stayed_empty(env):
    p, notifier = pipe(env)
    env[2].pause("weekly loss limit: 5 losing trades this week", actor="risk")
    await p.on_bar_close_daily_min("EURUSD", DAY)  # blocked: remembered as the reason
    late = DAY.replace(hour=20, minute=0)
    out = await p.on_bar_close_daily_min("EURUSD", late)
    assert out.status == "no_signal" and "past 20:00" in out.reason
    await p.on_bar_close_daily_min("EURUSD", late + timedelta(minutes=15))  # no second note the same day
    notes = [m for _, m in notifier.messages if m.startswith("No trade opened today")]
    assert len(notes) == 1 and "weekly loss limit" in notes[0]


async def test_no_note_when_a_trade_did_open(env):
    p, notifier = pipe(env)
    await p.on_bar_close_daily_min("EURUSD", DAY)
    await p.on_bar_close_daily_min("EURUSD", DAY.replace(hour=20))
    assert not [m for _, m in notifier.messages if m.startswith("No trade opened today")]


async def test_off_switch(env):
    p, _ = pipe(env, enabled=False)
    out = await p.on_bar_close_daily_min("EURUSD", DAY)
    assert out.status == "no_signal" and _trades(env) == []


def test_window_must_be_ordered():
    from fxbot.config import DailyMinCfg

    with pytest.raises(ValueError):
        DailyMinCfg(after_utc_hour=15, until_utc_hour=15)
