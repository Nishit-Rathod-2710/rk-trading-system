"""Research rule sets A / B / C (strategy/research_rules.py): prefilter exactness and the helper columns."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from fxbot.config import load_settings
from fxbot.indicators import add_indicators
from fxbot.strategy import research_rules as rr
from fxbot.timeutil import server_index_to_utc


def _frame(closes, freq, start):
    c = np.asarray(closes, dtype=float)
    idx = pd.date_range(start, periods=len(c), freq=freq, tz="UTC")
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) + 0.4, "low": np.minimum(o, c) - 0.4, "close": c,
                         "tick_volume": 100, "spread": 20}, index=idx)


@pytest.fixture(scope="module")
def setup():
    s, _ = load_settings()
    rng = np.random.default_rng(11)
    up = add_indicators(_frame(np.linspace(1000, 1400, 400), "1D", "2020-01-01"), s.strategy)
    down = add_indicators(_frame(np.linspace(1400, 1000, 400), "1D", "2020-01-01"), s.strategy)
    entry = add_indicators(_frame(1300 + np.cumsum(rng.normal(0, 2.0, 1200)), "1h", "2021-02-01"), s.strategy)
    return s, up, down, entry


def _exact(s, trend, entry, ev, pre, params, is_up):
    n = len(entry)
    up = np.full(n, is_up)
    mask = pre(entry, up, ~up, params)
    hits = 0
    for i in range(250, n):
        res = ev("XAUUSD", trend, entry.iloc[: i + 1], s.strategy, "H1", params=params)
        assert (res.signal is not None) == bool(mask[i]), i
        hits += res.signal is not None
    return hits


@pytest.mark.parametrize("dip", ["fast", "slow"])
def test_trend_long_prefilter_exact_and_buy_only(setup, dip):
    s, up, down, entry = setup
    p = rr.TrendLongParams(dip, 2.0, 3.0)
    assert _exact(s, up, entry, rr.trend_long_evaluate, rr.trend_long_prefilter, p, True) > 0
    assert _exact(s, down, entry, rr.trend_long_evaluate, rr.trend_long_prefilter, p, False) == 0


def test_dip_prefilter_exact_both_directions(setup):
    s, up, down, entry = setup
    e = rr.dip_columns(entry)
    p = rr.DipParams(10.0, 2.0, 1.0)
    assert _exact(s, up, e, rr.dip_evaluate, rr.dip_prefilter, p, True) > 0
    assert _exact(s, down, e, rr.dip_evaluate, rr.dip_prefilter, p, False) > 0
    res = None
    for i in range(250, len(e)):
        res = rr.dip_evaluate("XAUUSD", up, e.iloc[: i + 1], s.strategy, "H1", params=p)
        if res.signal:
            break
    assert res.signal.direction == "buy" and abs(res.signal.reward_risk - 0.5) < 1e-9


def test_rsi_extremes():
    assert rr.rsi(pd.Series(np.arange(50.0))).iloc[-1] == 100.0
    assert rr.rsi(pd.Series(np.arange(50.0, 0, -1))).iloc[-1] < 1.0


@pytest.fixture(scope="module")
def london():
    s, _ = load_settings()
    rng = np.random.default_rng(5)
    e = add_indicators(_frame(2000 + np.cumsum(rng.normal(0, 0.8, 96 * 20)), "15min", "2025-03-03"), s.strategy)
    return s, rr.london_columns(e)


def test_london_asian_range(london):
    _, e = london
    utc = server_index_to_utc(e.index)
    day = pd.Timestamp("2025-03-05", tz="UTC")
    asia = (utc.normalize() == day) & (utc.hour < 7)
    later = (utc.normalize() == day) & (utc.hour >= 7)
    assert asia.sum() == 28
    assert np.allclose(e.loc[later, "asia_hi"], e.loc[asia, "high"].max())
    assert e.loc[asia, "asia_hi"].isna().all()  # not known yet during the Asian session


@pytest.mark.parametrize("trend", ["none", "trend"])
def test_london_prefilter_exact(london, trend):
    s, e = london
    trend_df = add_indicators(_frame(np.linspace(1500, 2000, 400), "1h", "2025-01-01"), s.strategy)
    p = rr.LondonParams(trend, "range", 1.5, 13)
    n = len(e)
    up = np.ones(n, dtype=bool)
    mask = rr.london_prefilter(e, up, ~up, p)
    hits = 0
    for i in range(3, n):
        res = rr.london_evaluate("XAUUSD", trend_df, e.iloc[: i + 1], s.strategy, "M15", params=p)
        assert (res.signal is not None) == bool(mask[i]), i
        if res.signal:
            hits += 1
            h = res.signal.context
            assert res.signal.sl == (h["asia_lo"] if res.signal.direction == "buy" else h["asia_hi"])
    assert hits > 0


async def test_live_pipeline_runs_london_rules_without_ai(tmp_path, london):
    """strategy.rule_set london: the live pipeline uses the London rules; with jev and sentiment off an auto
    signal opens at full size with no approval card."""
    from fake_mt5 import FakeGateway, symbol_ns

    from fxbot.core.notifier import ConsoleNotifier
    from fxbot.core.pipeline import Pipeline
    from fxbot.core.state import RunState
    from fxbot.mt5.market_data import MarketData
    from fxbot.storage.db import Database
    from fxbot.trading.executor import Executor

    s, e = london
    s = s.model_copy(deep=True)
    s.mode, s.symbols = "auto", ["XAUUSD"]
    s.timeframes.entry, s.timeframes.trend = "M15", "H1"
    s.strategy.rule_set = "london"
    s.strategy.london.trend = "none"
    s.ai.jev_enabled = s.ai.sentiment_enabled = False
    s.risk.max_spread_atr = s.risk.max_spread_price = None
    s.strategy.min_sl_price = None
    p = rr.LondonParams("none", "range", 2.5, 13)
    up = np.ones(len(e), dtype=bool)
    hits = np.flatnonzero(rr.london_prefilter(e, up, ~up, p))
    i = int([h for h in hits if e.index[h].weekday() < 4][-1])
    cols = ["open", "high", "low", "close", "tick_volume", "spread"]
    bars = e[cols].assign(real_volume=0).iloc[: i + 2]  # the last row is the forming bar, dropped by MarketData.bars
    trend = _frame(np.linspace(1500, 2000, 700), "1h", "2025-02-01").assign(real_volume=0)
    gw = FakeGateway(symbols={"XAUUSD": symbol_ns("XAUUSD", 2, 0.01, 100, "XAU", "USD", tick_value=0.1)})
    gw.frames[("XAUUSD", "M15")] = bars
    gw.frames[("XAUUSD", "H1")] = trend[trend.index <= bars.index[-1]]
    c = float(bars["close"].iloc[-2])
    gw.ticks["XAUUSD"] = (c, c + 0.2)
    db = Database(tmp_path / "t.db")
    state = RunState(db, tmp_path / "kill.flag")
    pl = Pipeline(s, db, state, MarketData(gw), Executor(s, gw, state, db), ConsoleNotifier(), news=None, jev=None)
    from fxbot.timeutil import server_to_utc

    now = server_to_utc((bars.index[-1] + pd.Timedelta(minutes=1)).to_pydatetime())
    out = await pl.on_bar_close("XAUUSD", now)
    assert out.status == "opened", out.reason
    assert "london" in str(out.details) or gw.positions
