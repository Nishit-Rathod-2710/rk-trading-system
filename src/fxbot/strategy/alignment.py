"""Align the trend timeframe to an entry bar without lookahead."""

from __future__ import annotations

import pandas as pd

from fxbot.mt5.market_data import TF_MINUTES


def closed_trend_bars(trend_df: pd.DataFrame, entry_bar_time: pd.Timestamp, entry_tf: str, trend_tf: str):
    """Trend bars that had fully closed when the entry bar (opened at ``entry_bar_time``) closed."""
    entry_close = entry_bar_time + pd.Timedelta(minutes=TF_MINUTES[entry_tf])
    cutoff = entry_close - pd.Timedelta(minutes=TF_MINUTES[trend_tf])
    return trend_df.loc[:cutoff]
