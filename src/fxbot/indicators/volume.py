"""Volume trend indicators (forex uses MT5 tick volume)."""

from __future__ import annotations

import pandas as pd

from fxbot.indicators.core import sma


def volume_features(df: pd.DataFrame, ma_period: int = 20) -> pd.DataFrame:
    vol = df["tick_volume"].astype(float)
    vol_ma = sma(vol, ma_period)
    ratio = vol / vol_ma
    # Volume trend: is the short volume average rising vs the longer one?
    trend = sma(vol, max(ma_period // 4, 2)) / vol_ma - 1
    # On-balance volume as a cumulative pressure gauge.
    direction = (df["close"].diff() > 0).astype(int) - (df["close"].diff() < 0).astype(int)
    obv = (direction * vol).cumsum()
    return pd.DataFrame({"vol_ma": vol_ma, "vol_ratio": ratio, "vol_trend": trend, "obv": obv}, index=df.index)


def volume_confirms(vol_ratio: float, min_ratio: float = 1.0) -> bool:
    return pd.notna(vol_ratio) and vol_ratio >= min_ratio
