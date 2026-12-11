"""Supertrend (ATR bands with trailing final bands, standard algorithm)."""

from __future__ import annotations

import numpy as np
import pandas as pd

from fxbot.indicators.core import atr


def supertrend(df: pd.DataFrame, period: int = 10, multiplier: float = 3.0) -> pd.DataFrame:
    """Returns columns: st (line), st_dir (+1 up / -1 down, 0 before warm-up), st_flip (bool)."""
    a = atr(df, period, method="wilder").to_numpy()
    high, low, close = (df[c].to_numpy(dtype=float) for c in ("high", "low", "close"))
    hl2 = (high + low) / 2
    basic_up = hl2 + multiplier * a
    basic_dn = hl2 - multiplier * a

    n = len(df)
    final_up = np.full(n, np.nan)
    final_dn = np.full(n, np.nan)
    direction = np.zeros(n, dtype=int)
    line = np.full(n, np.nan)

    start = int(np.argmax(~np.isnan(a))) if (~np.isnan(a)).any() else n
    for i in range(start, n):
        if i == start:
            final_up[i], final_dn[i] = basic_up[i], basic_dn[i]
            direction[i] = 1 if close[i] >= hl2[i] else -1
        else:
            final_up[i] = (
                basic_up[i] if basic_up[i] < final_up[i - 1] or close[i - 1] > final_up[i - 1] else final_up[i - 1]
            )
            final_dn[i] = (
                basic_dn[i] if basic_dn[i] > final_dn[i - 1] or close[i - 1] < final_dn[i - 1] else final_dn[i - 1]
            )
            prev = direction[i - 1]
            if prev == -1 and close[i] > final_up[i]:
                direction[i] = 1
            elif prev == 1 and close[i] < final_dn[i]:
                direction[i] = -1
            else:
                direction[i] = prev
        line[i] = final_dn[i] if direction[i] == 1 else final_up[i]

    dir_s = pd.Series(direction, index=df.index)
    flip = (dir_s != dir_s.shift(1)) & (dir_s.shift(1) != 0) & (dir_s != 0)
    return pd.DataFrame({"st": line, "st_dir": dir_s, "st_flip": flip.fillna(False)}, index=df.index)
