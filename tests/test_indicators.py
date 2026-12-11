from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from conftest import make_ohlc

from fxbot.config import StrategyCfg
from fxbot.indicators import add_indicators
from fxbot.indicators.core import atr, crossed_above, ema, macd, rma, sma, true_range
from fxbot.indicators.fibonacci import FibLeg, in_zone, latest_leg, nearest_level
from fxbot.indicators.sr_levels import cluster_levels, nearest_above, nearest_below
from fxbot.indicators.supertrend import supertrend
from fxbot.indicators.swings import Swing, alternating, find_swings
from fxbot.indicators.trendlines import is_broken, resistance_line, support_line
from fxbot.indicators.volume import volume_features


def ts(i: int) -> pd.Timestamp:
    return pd.Timestamp("2026-01-01", tz="UTC") + pd.Timedelta(minutes=15 * i)


# Moving averages ---------------------------------------------------------------
def test_ema_golden_values():
    s = pd.Series([1, 2, 3, 4, 5], dtype=float)
    assert ema(s, 3).tolist() == pytest.approx([1, 1.5, 2.25, 3.125, 4.0625])


def test_sma_warmup_is_nan():
    s = pd.Series([1, 2, 3, 4], dtype=float)
    out = sma(s, 3)
    assert np.isnan(out.iloc[1]) and out.iloc[2] == pytest.approx(2) and out.iloc[3] == pytest.approx(3)


def test_rma_wilder_golden_values():
    s = pd.Series([1, 2, 3, 4, 5, 6], dtype=float)
    out = rma(s, 3)
    assert np.isnan(out.iloc[1])
    assert out.iloc[2:].tolist() == pytest.approx([2.0, 8 / 3, (8 / 3 * 2 + 5) / 3, ((8 / 3 * 2 + 5) / 3 * 2 + 6) / 3])


def test_true_range_uses_previous_close_gap():
    df = pd.DataFrame({"high": [10, 12, 11.5], "low": [9, 11, 8], "close": [9.5, 11.5, 10]})
    # bar1: max(1, |12-9.5|, |11-9.5|) = 2.5 ; bar2: max(3.5, 0, 3.5) = 3.5
    assert true_range(df).tolist() == pytest.approx([1, 2.5, 3.5])


def test_atr_sma_matches_manual():
    df = pd.DataFrame({"high": [10, 12, 11.5, 12], "low": [9, 11, 8, 11], "close": [9.5, 11.5, 10, 11.8]})
    # TR = [1, 2.5, 3.5, 2.0]
    assert atr(df, 2, method="sma").tolist()[1:] == pytest.approx([1.75, 3.0, 2.75])


def test_macd_line_and_sma_signal():
    s = pd.Series(np.linspace(1.0, 2.0, 60))
    m = macd(s, 12, 26, 9, signal_method="sma")
    expected_line = ema(s, 12) - ema(s, 26)
    assert m["macd"].tolist() == pytest.approx(expected_line.tolist())
    assert m["macd_signal"].iloc[-1] == pytest.approx(expected_line.iloc[-9:].mean())
    assert m["macd_hist"].iloc[-1] == pytest.approx(m["macd"].iloc[-1] - m["macd_signal"].iloc[-1])


def test_crossed_above():
    a = pd.Series([1, 2, 3, 2, 4.0])
    b = pd.Series([2, 2, 2, 2, 2.0])
    assert crossed_above(a, b).tolist() == [False, False, True, False, True]


# Supertrend -------------------------------------------------------------------
def test_supertrend_follows_trend_and_flips_once(trend_up_then_down):
    st = supertrend(trend_up_then_down, 10, 3.0)
    assert (st["st_dir"].iloc[30:110] == 1).all()
    assert (st["st_dir"].iloc[-40:] == -1).all()
    assert st["st_flip"].sum() == 1
    # In an uptrend the line sits below price, in a downtrend above it.
    assert (st["st"].iloc[30:110] < trend_up_then_down["close"].iloc[30:110]).all()
    assert (st["st"].iloc[-40:] > trend_up_then_down["close"].iloc[-40:]).all()


# Volume -----------------------------------------------------------------------
def test_volume_ratio_detects_spike():
    vol = [100] * 30 + [300]
    df = make_ohlc(np.linspace(1.1, 1.11, 31), volume=vol)
    vf = volume_features(df, 20)
    assert vf["vol_ratio"].iloc[-2] == pytest.approx(1.0)
    assert vf["vol_ratio"].iloc[-1] == pytest.approx(300 / ((19 * 100 + 300) / 20))


# Swings -----------------------------------------------------------------------
def zigzag_frame():
    # lows at bars 5, 15 (higher low), highs at 10, 20 (higher high)
    closes = [1.10, 1.098, 1.096, 1.094, 1.092, 1.090, 1.094, 1.098, 1.102, 1.106, 1.110,
              1.107, 1.104, 1.101, 1.098, 1.095, 1.100, 1.105, 1.110, 1.115, 1.120,
              1.117, 1.114, 1.111, 1.108]
    df = make_ohlc(closes, spread=0.0)
    # Flat bars (open = high = low = close) so each pivot sits exactly on its bar.
    for col in ("open", "high", "low"):
        df[col] = df["close"]
    return df


def test_find_swings_no_lookahead():
    df = zigzag_frame()
    sw = find_swings(df, strength=3)
    kinds = [(s.pos, s.kind) for s in sw]
    assert (5, "low") in kinds and (10, "high") in kinds and (15, "low") in kinds and (20, "high") in kinds
    assert all(s.pos <= len(df) - 1 - 3 for s in sw)
    # If the frame ends right at bar 20, it cannot be a confirmed pivot yet.
    assert all(s.pos != 20 for s in find_swings(df.iloc[:22], strength=3))


def test_alternating_keeps_extremes():
    sw = [Swing(1, ts(1), 1.0, "low"), Swing(2, ts(2), 0.9, "low"), Swing(3, ts(3), 1.2, "high"),
          Swing(4, ts(4), 1.3, "high"), Swing(5, ts(5), 1.1, "low")]
    alt = alternating(sw)
    assert [(s.kind, s.price) for s in alt] == [("low", 0.9), ("high", 1.3), ("low", 1.1)]


# Fibonacci --------------------------------------------------------------------
def test_fib_levels_up_leg():
    leg = FibLeg("up", Swing(0, ts(0), 1.1000, "low"), Swing(10, ts(10), 1.1100, "high"))
    assert leg.retracement(0.618) == pytest.approx(1.10382)
    assert leg.retracement(0.5) == pytest.approx(1.1050)
    assert leg.extension(1.272) == pytest.approx(1.11272)
    assert leg.extension(1.618) == pytest.approx(1.11618)
    assert leg.retracement_of(1.1050) == pytest.approx(0.5)
    assert in_zone(leg, 1.1045, 0.382, 0.618)
    assert not in_zone(leg, 1.1090, 0.382, 0.618)
    assert nearest_level(leg, 1.1040, [0.382, 0.5, 0.618])[0] == 0.618


def test_fib_levels_down_leg():
    leg = FibLeg("down", Swing(0, ts(0), 150.00, "high"), Swing(10, ts(10), 148.00, "low"))
    assert leg.retracement(0.618) == pytest.approx(149.236)
    assert leg.extension(1.272) == pytest.approx(147.456)
    assert leg.retracement_of(149.0) == pytest.approx(0.5)


def test_latest_leg_from_zigzag():
    sw = find_swings(zigzag_frame(), strength=3)
    up = latest_leg(sw, "up")
    assert up is not None and up.start.pos == 15 and up.end.pos == 20
    down = latest_leg(sw, "down")
    assert down is not None and down.start.pos == 10 and down.end.pos == 15


# Trend lines ------------------------------------------------------------------
def test_support_line_through_higher_lows():
    sw = [Swing(0, ts(0), 1.1000, "low"), Swing(5, ts(5), 1.1100, "high"), Swing(10, ts(10), 1.1050, "low"),
          Swing(15, ts(15), 1.1200, "high"), Swing(20, ts(20), 1.1100, "low")]
    line = support_line(sw, tolerance=0.0003)
    assert line is not None
    assert line.slope == pytest.approx(0.0005)
    assert line.touches == 3  # all three lows sit on the line
    assert line.value_at(30) == pytest.approx(1.1150)
    assert is_broken(line, 30, 1.1140, 0.0003) and not is_broken(line, 30, 1.1149, 0.0003)


def test_resistance_line_needs_lower_highs():
    rising_highs = [Swing(0, ts(0), 1.10, "high"), Swing(5, ts(5), 1.12, "high")]
    assert resistance_line(rising_highs, 0.0003) is None
    falling = [Swing(0, ts(0), 1.12, "high"), Swing(5, ts(5), 1.11, "high")]
    line = resistance_line(falling, 0.0003)
    assert line is not None and line.slope < 0


# Support / resistance --------------------------------------------------------
def test_cluster_levels_and_nearest():
    sw = [Swing(1, ts(1), 1.1000, "low"), Swing(2, ts(2), 1.1002, "low"), Swing(3, ts(3), 1.1100, "high"),
          Swing(4, ts(4), 1.1101, "high"), Swing(5, ts(5), 1.1099, "high")]
    levels = cluster_levels(sw, tolerance=0.0003)
    assert len(levels) == 2
    assert levels[1].touches == 3 and levels[1].price == pytest.approx(1.1100)
    assert nearest_above(levels, 1.1050).price == pytest.approx(1.1100)
    assert nearest_below(levels, 1.1050).price == pytest.approx(1.1001)
    assert nearest_above(levels, 1.1050, min_touches=4) is None


# Engine -----------------------------------------------------------------------
def test_add_indicators_columns_and_no_mutation(trend_up_then_down):
    df = trend_up_then_down
    out = add_indicators(df, StrategyCfg())
    for col in ["ema_fast", "ema_slow", "ema_trend", "atr", "macd", "macd_signal", "macd_hist", "st", "st_dir",
                "vol_ratio"]:
        assert col in out.columns
    assert "ema_fast" not in df.columns
    assert len(out) == len(df)


def test_indicators_have_no_lookahead(trend_up_then_down):
    """Values at bar i must not change when later bars are added."""
    df = trend_up_then_down
    full = add_indicators(df, StrategyCfg())
    part = add_indicators(df.iloc[:150], StrategyCfg())
    cols = ["ema_fast", "ema_trend", "atr", "macd", "macd_signal", "st", "st_dir", "vol_ratio"]
    pd.testing.assert_frame_equal(full[cols].iloc[:150], part[cols], check_exact=False, rtol=1e-12)
