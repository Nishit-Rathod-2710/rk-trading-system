"""Indicator engine (PLAN.md Phase 2)."""

from __future__ import annotations

import pandas as pd

from fxbot.config import StrategyCfg
from fxbot.indicators.core import atr, ema, macd, rsi
from fxbot.indicators.supertrend import supertrend
from fxbot.indicators.volume import volume_features


def add_indicators(df: pd.DataFrame, cfg: StrategyCfg) -> pd.DataFrame:
    """Return a copy of an OHLCV frame with all column-type indicators added."""
    out = df.copy()
    c = out["close"]
    out["ema_fast"] = ema(c, cfg.ema.fast)
    out["ema_slow"] = ema(c, cfg.ema.slow)
    out["ema_trend"] = ema(c, cfg.ema.trend)
    out["atr"] = atr(out, cfg.atr_period, method="wilder")
    out["rsi"] = rsi(c, cfg.filters.rsi.period)
    out = out.join(macd(c, cfg.macd.fast, cfg.macd.slow, cfg.macd.signal))
    out = out.join(supertrend(out, cfg.supertrend.period, cfg.supertrend.multiplier))
    out = out.join(volume_features(out, cfg.volume.ma_period))
    return out
