"""Research round s5 rule sets (strategy/s5_rules.py): the vectorised prefilter must match bar-by-bar evaluate."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from fxbot.config import load_settings
from fxbot.indicators import add_indicators
from fxbot.strategy.rules import trend_direction
from fxbot.strategy.s5_rules import S5Params, adx, s5_columns, s5_evaluate, s5_prefilter


def _frames(seed: int = 7, n: int = 1500):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2025-01-06", periods=n, freq="1h", tz="UTC")  # server-time index, as the bars are
    regime = np.where((np.arange(n) // 200) % 2 == 0, 0.6, 0.0)  # trending and flat stretches
    close = 2000 + np.cumsum(rng.normal(regime, 3.0))
    open_ = np.concatenate([[close[0]], close[:-1]])
    high = np.maximum(open_, close) + rng.uniform(0.2, 3.0, n)
    low = np.minimum(open_, close) - rng.uniform(0.2, 3.0, n)
    df = pd.DataFrame({"open": open_, "high": high, "low": low, "close": close, "tick_volume": 100,
                       "spread": 20}, index=idx)
    s, _ = load_settings()
    e = add_indicators(df, s.strategy)
    events = [idx[i] + pd.Timedelta(minutes=30) for i in range(300, n, 97)]
    e = s5_columns(e, events)
    trend = add_indicators(df.iloc[::4], s.strategy)  # stand-in trend frame, the same for every bar here
    return s, e, trend


PARAMS = [S5Params("regime", adx_min=20, bb_k=2.0), S5Params("regime", adx_min=25, bb_k=2.5),
          S5Params("cross", trend="none", pair="9/21"), S5Params("cross", trend="trend", pair="21/50"),
          S5Params("news", mode="momentum", min_move=0.5), S5Params("news", mode="fade", min_move=1.0),
          S5Params("squeeze", trend="none", n=50), S5Params("squeeze", trend="trend", n=100)]


@pytest.mark.parametrize("p", PARAMS, ids=lambda p: f"{p.kind}-{p.trend}")
def test_prefilter_matches_evaluate(p):
    s, e, trend = _frames()
    tdir = trend_direction(trend, s.strategy)
    up = np.full(len(e), tdir == "up")
    down = np.full(len(e), tdir == "down")
    pre = s5_prefilter(e, up, down, p)
    got = np.array([s5_evaluate("XAUUSD", trend, e.iloc[i - 2:i + 1], s.strategy, "H1", p).signal is not None
                    for i in range(300, len(e))])
    assert (pre[300:] == got).all(), np.flatnonzero(pre[300:] != got)[:5]
    assert got.sum() > 0  # the synthetic data gives every rule something to trade


def test_signal_levels_and_news_move():
    s, e, trend = _frames()
    p = S5Params("cross", trend="none", pair="9/21", sl_atr=2.0, tp_r=2.5)
    pre = s5_prefilter(e, np.zeros(len(e), bool), np.zeros(len(e), bool), p)
    i = int(np.flatnonzero(pre[300:])[0]) + 300
    sig = s5_evaluate("XAUUSD", trend, e.iloc[i - 2:i + 1], s.strategy, "H1", p).signal
    assert sig.risk_distance == pytest.approx(2.0 * sig.atr) and sig.reward_risk == pytest.approx(2.5)
    k0 = int(np.flatnonzero(e["news_sig"].to_numpy())[0]) - 1  # the release bar
    expect = (e["close"].iloc[k0 + 1] - e["open"].iloc[k0]) / e["atr"].iloc[k0 - 1]
    assert e["news_move_atr"].iloc[k0 + 1] == pytest.approx(expect)


def test_adx_is_bounded_and_rises_in_a_trend():
    idx = pd.date_range("2025-01-01", periods=300, freq="1h")
    up = np.linspace(100, 200, 300)
    df = pd.DataFrame({"open": up - 0.1, "high": up + 0.3, "low": up - 0.3, "close": up}, index=idx)
    a = adx(df).dropna()
    assert ((a >= 0) & (a <= 100)).all() and a.iloc[-1] > 50
