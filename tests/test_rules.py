from __future__ import annotations

import numpy as np
import pytest
from conftest import make_ohlc

from fxbot.config import StrategyCfg
from fxbot.indicators import add_indicators
from fxbot.strategy.rules import evaluate, trend_direction

CFG = StrategyCfg(min_rule_score=0.8)


def setup_frames(sign=1, pull_depth=0.0040, trigger=0.0012, trigger_vol=180, trend_slope=0.03):
    """Drift, impulse leg of 80 pips, pullback of ``pull_depth``, then one trigger bar."""
    base = 1.1000
    drift = base + sign * np.linspace(0, 0.0060, 260) + 0.0002 * np.sin(np.arange(260) / 3)
    leg = drift[-1] + sign * np.linspace(0, 0.0080, 16)[1:]
    pull = leg[-1] - sign * np.linspace(0, pull_depth, 9)[1:]
    closes = np.concatenate([drift, leg, pull, [pull[-1] + sign * trigger]])
    vol = np.full(len(closes), 100)
    vol[-1] = trigger_vol
    entry = add_indicators(make_ohlc(closes, spread=0.00015, volume=vol), CFG)
    trend = add_indicators(make_ohlc(1.1 + sign * np.linspace(0, trend_slope, 300)), CFG)
    return trend, entry


@pytest.mark.parametrize("sign", [1, -1])
def test_signal_long_and_short(sign):
    trend, entry = setup_frames(sign)
    r = evaluate("EURUSD", trend, entry, CFG)
    assert r.signal is not None, r.reject_reason
    s = r.signal
    assert s.direction == ("buy" if sign == 1 else "sell")
    assert (s.entry - s.sl) * sign > 0 and (s.tp - s.entry) * sign > 0
    assert s.reward_risk > 1.5
    assert s.checks["fib_zone"] == 0.5
    assert s.rule_score == pytest.approx(0.8)
    assert len(s.reasons) >= 6
    assert s.bar_time == entry.index[-1]
    assert s.context["leg_id"].startswith(f"EURUSD:{'up' if sign == 1 else 'down'}:")


def test_trend_alignment_has_no_lookahead():
    import pandas as pd

    from fxbot.strategy.alignment import closed_trend_bars

    idx = pd.date_range("2026-11-10 10:00", periods=4, freq="60min", tz="UTC")
    h1 = pd.DataFrame({"close": [1, 2, 3, 4]}, index=idx)
    # M15 bar opening 11:30 closes 11:45: only the 10:00 H1 bar has closed (11:00 closes at 12:00).
    assert list(closed_trend_bars(h1, pd.Timestamp("2026-11-10 11:30", tz="UTC"), "M15", "H1").close) == [1]
    # M15 bar opening 11:45 closes 12:00: the 11:00 H1 bar has just closed too.
    assert list(closed_trend_bars(h1, pd.Timestamp("2026-11-10 11:45", tz="UTC"), "M15", "H1").close) == [1, 2]


def test_no_trend_rejected():
    trend, entry = setup_frames(1)
    flat = add_indicators(make_ohlc(1.1 + 0.0003 * np.sin(np.arange(300) / 5)), CFG)
    assert trend_direction(flat) is None
    assert evaluate("EURUSD", flat, entry, CFG).reject_reason == "no clear trend on trend timeframe"


def test_deep_pullback_invalidates():
    trend, entry = setup_frames(1, pull_depth=0.0070)  # ~0.87 of the leg
    r = evaluate("EURUSD", trend, entry, CFG)
    assert r.signal is None and "0.786" in r.reject_reason


def test_shallow_pullback_not_in_zone():
    trend, entry = setup_frames(1, pull_depth=0.0015, trigger=0.0002)
    r = evaluate("EURUSD", trend, entry, CFG)
    assert r.signal is None and r.reject_reason == "price not in the Fibonacci zone"


def test_bearish_last_bar_is_no_trigger():
    trend, entry = setup_frames(1, trigger=-0.0003)
    r = evaluate("EURUSD", trend, entry, CFG)
    assert r.signal is None


def test_low_rule_score_rejected_but_signal_kept_for_logging():
    trend, entry = setup_frames(1, trigger_vol=50)  # volume check fails too, score 0.6
    r = evaluate("EURUSD", trend, entry, CFG)
    assert r.signal is None and r.reject_reason.startswith("rule score 0.60")
    assert r.diagnostics["signal"].rule_score == pytest.approx(0.6)


def test_not_enough_history():
    trend, entry = setup_frames(1)
    assert evaluate("EURUSD", trend.iloc[:50], entry, CFG).reject_reason == "not enough history"


def test_trend_strength_filter():
    weak_cfg = StrategyCfg(min_rule_score=0.8, min_trend_slope_atr=50.0)
    trend, entry = setup_frames(1)
    assert trend_direction(trend, CFG) == "up"
    assert trend_direction(trend, weak_cfg) is None  # slope far below 50 ATR
    assert evaluate("EURUSD", trend, entry, weak_cfg).reject_reason == "no clear trend on trend timeframe"
    mild = StrategyCfg(min_rule_score=0.8, min_trend_slope_atr=0.1)
    assert trend_direction(trend, mild) == "up"
