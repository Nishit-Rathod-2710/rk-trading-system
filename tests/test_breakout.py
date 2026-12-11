"""Breakout rules (strategy/breakout.py), the backtester rule-set hook and the lot cap."""

from __future__ import annotations

import numpy as np
import pandas as pd

from fxbot.backtest.engine import Backtester, SymbolData
from fxbot.config import load_settings
from fxbot.indicators import add_indicators
from fxbot.mt5.market_data import SymbolSpec
from fxbot.risk.sizing import lot_ceiling, position_size
from fxbot.strategy import breakout
from fxbot.strategy.breakout import BreakoutParams, channel_breaks

SPEC = SymbolSpec("XAUUSD", 2, 0.01, 0.01, 1.0, 0.01, 100.0, 0.01, 0, 3, 100.0, "XAU", "USD", True)


def _frame(closes, freq="1h", start="2024-01-01"):
    c = np.asarray(closes, dtype=float)
    idx = pd.date_range(start, periods=len(c), freq=freq, tz="UTC")
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) + 0.5, "low": np.minimum(o, c) - 0.5, "close": c,
                         "tick_volume": 100, "spread": 20}, index=idx)


def test_channel_break_fires_on_first_close_only():
    closes = [100.0] * 30 + [105.0, 106.0, 107.0]
    up, down = channel_breaks(_frame(closes), 20)
    assert up[30] and not up[31] and not up[32]  # later closes are above the channel too, but not fresh
    assert not down.any()


def test_channel_break_down():
    closes = [100.0] * 30 + [95.0]
    up, down = channel_breaks(_frame(closes), 20)
    assert down[30] and not up.any()


def _trend_setup():
    s, _ = load_settings()
    rng = np.random.default_rng(7)
    trend = add_indicators(_frame(np.linspace(1000, 1400, 400), "1D", "2020-01-01"), s.strategy)
    walk = 1300 + np.cumsum(rng.normal(0.05, 2.0, 1500))
    entry = add_indicators(_frame(walk, "1h", "2021-02-01"), s.strategy)
    return s, trend, entry


def test_evaluate_long_breakout_levels():
    s, trend, entry = _trend_setup()
    p = BreakoutParams(20, 2.0, 3.0)
    up, _ = channel_breaks(entry, 20)
    hits = [i for i in range(300, len(entry)) if up[i] and entry["st_dir"].iloc[i] == 1]
    assert hits, "synthetic walk should contain an up-breakout"
    i = hits[0]
    res = breakout.evaluate("XAUUSD", trend, entry.iloc[: i + 1], s.strategy, "H1", p)
    sig = res.signal
    assert sig is not None and sig.direction == "buy"
    atr = float(entry["atr"].iloc[i])
    assert abs((sig.entry - sig.sl) - 2.0 * atr) < 1e-9
    assert abs(sig.reward_risk - 3.0) < 1e-9
    assert sig.context["opposing_sr"] is None


def test_prefilter_matches_evaluate():
    """The vectorised prefilter must keep every bar where evaluate gives a signal (exactness)."""
    s, trend, entry = _trend_setup()
    p = BreakoutParams(20, 2.0, 3.0)
    up_tr = np.ones(len(entry), dtype=bool)
    mask = breakout.prefilter(entry, up_tr, ~up_tr, p)
    for i in range(300, len(entry)):
        res = breakout.evaluate("XAUUSD", trend, entry.iloc[: i + 1], s.strategy, "H1", p)
        assert (res.signal is not None) == bool(mask[i]), i


def test_backtester_uses_custom_rule_set():
    s, trend, entry = _trend_setup()
    s = s.model_copy(deep=True)
    s.timeframes.entry, s.timeframes.trend = "H1", "D1"
    s.risk.max_spread_atr = None
    s.risk.max_spread_price = None
    p = BreakoutParams(20, 2.0, 3.0)
    calls = []

    def ev(*a, **k):
        r = breakout.evaluate(*a, params=p, **k)
        calls.append(r.signal is not None)
        return r

    bt = Backtester(s, {"XAUUSD": SymbolData(SPEC, entry, trend)}, enforce_kill_switch=False, evaluator=ev,
                    prefilter=lambda e, u, d: breakout.prefilter(e, u, d, p))
    r = bt.run()
    assert calls and all(calls)  # only prefiltered bars reach the evaluator, and each gives a signal
    assert r.trades


def test_lot_cap():
    assert lot_ceiling(1000, None) is None
    assert lot_ceiling(1000, 0.05) == 0.05
    # 100k equity, 1% risk, 1 USD stop -> 10 lots uncapped; the cap of 0.05 per 1,000 allows 5
    big = position_size(100_000, 1.0, 1.0, SPEC)
    capped = position_size(100_000, 1.0, 1.0, SPEC, max_lots=lot_ceiling(100_000, 0.05))
    assert big.lots == 10.0 and capped.lots == 5.0 and "lot cap" in capped.reason
    assert capped.risk_amount == 500.0
    # a cap under the minimum lot skips the trade
    tiny = position_size(100, 1.0, 0.1, SPEC, max_lots=lot_ceiling(100, 0.05))
    assert tiny.lots == 0.0
