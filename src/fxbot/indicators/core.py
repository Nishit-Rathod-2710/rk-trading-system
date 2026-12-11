"""Moving averages, ATR, MACD and RSI.

Conventions (checked against MetaTrader 5 built-ins):
  * EMA: seeded with the first price, alpha = 2 / (period + 1). Same as MT5 iMA(MODE_EMA)
    and pandas ewm(adjust=False).
  * ATR: MT5's iATR uses a *simple* average of true range. Wilder smoothing (RMA) is what
    TradingView uses for ATR and Supertrend. Both are available via ``method``.
  * MACD signal: MT5's iMACD uses an SMA of the MACD line; most platforms use an EMA.
    Both are available via ``signal_method``.
"""

from __future__ import annotations

from typing import Literal

import numpy as np
import pandas as pd


def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False).mean()


def sma(series: pd.Series, period: int) -> pd.Series:
    return series.rolling(period, min_periods=period).mean()


def rma(series: pd.Series, period: int) -> pd.Series:
    """Wilder's moving average, seeded with the SMA of the first ``period`` values."""
    values = series.to_numpy(dtype=float)
    out = np.full(len(values), np.nan)
    valid = np.flatnonzero(~np.isnan(values))
    if len(valid) < period:
        return pd.Series(out, index=series.index)
    start = valid[0]
    seed_end = start + period
    out[seed_end - 1] = values[start:seed_end].mean()
    for i in range(seed_end, len(values)):
        out[i] = (out[i - 1] * (period - 1) + values[i]) / period
    return pd.Series(out, index=series.index)


def true_range(df: pd.DataFrame) -> pd.Series:
    prev_close = df["close"].shift(1)
    tr = pd.concat(
        [df["high"] - df["low"], (df["high"] - prev_close).abs(), (df["low"] - prev_close).abs()], axis=1
    ).max(axis=1)
    tr.iloc[0] = df["high"].iloc[0] - df["low"].iloc[0]
    return tr


def atr(df: pd.DataFrame, period: int = 14, method: Literal["sma", "wilder"] = "wilder") -> pd.Series:
    tr = true_range(df)
    return sma(tr, period) if method == "sma" else rma(tr, period)


def macd(
    close: pd.Series,
    fast: int = 12,
    slow: int = 26,
    signal: int = 9,
    signal_method: Literal["ema", "sma"] = "ema",
) -> pd.DataFrame:
    line = ema(close, fast) - ema(close, slow)
    sig = ema(line, signal) if signal_method == "ema" else sma(line, signal)
    return pd.DataFrame({"macd": line, "macd_signal": sig, "macd_hist": line - sig}, index=close.index)


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """Wilder's RSI (MT5 iRSI and TradingView): RMA of gains over RMA of losses. 100 when there are no losses."""
    delta = close.diff()
    gain = rma(delta.clip(lower=0), period)
    loss = rma((-delta).clip(lower=0), period)
    rs = gain / loss
    out = 100 - 100 / (1 + rs)
    return out.where(loss != 0, 100.0).where(gain.notna())


def crossed_above(a: pd.Series, b: pd.Series | float) -> pd.Series:
    b_prev = b.shift(1) if isinstance(b, pd.Series) else b
    return (a > b) & (a.shift(1) <= b_prev)


def crossed_below(a: pd.Series, b: pd.Series | float) -> pd.Series:
    b_prev = b.shift(1) if isinstance(b, pd.Series) else b
    return (a < b) & (a.shift(1) >= b_prev)
