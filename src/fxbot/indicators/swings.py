"""Swing highs/lows (fractal pivots).

A bar is a swing high if its high is the highest of the ``strength`` bars on each side
(ties on the left allowed, strictly higher than the right side so equal highs give one pivot).
A pivot is only *confirmed* ``strength`` bars later, so nothing here looks ahead: the last
``strength`` bars of the frame can never be pivots.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class Swing:
    pos: int  # integer position in the frame
    time: pd.Timestamp
    price: float
    kind: Literal["high", "low"]


def find_swings(df: pd.DataFrame, strength: int = 3) -> list[Swing]:
    high = df["high"].to_numpy(dtype=float)
    low = df["low"].to_numpy(dtype=float)
    n = len(df)
    out: list[Swing] = []
    for i in range(strength, n - strength):
        lh, rh = high[i - strength : i], high[i + 1 : i + 1 + strength]
        if high[i] >= lh.max() and high[i] > rh.max():
            out.append(Swing(i, df.index[i], float(high[i]), "high"))
        ll, rl = low[i - strength : i], low[i + 1 : i + 1 + strength]
        if low[i] <= ll.min() and low[i] < rl.min():
            out.append(Swing(i, df.index[i], float(low[i]), "low"))
    out.sort(key=lambda s: (s.pos, 0 if s.kind == "high" else 1))
    return out


def alternating(swings: list[Swing]) -> list[Swing]:
    """Collapse runs of same-kind swings, keeping the most extreme one, so highs and lows alternate."""
    out: list[Swing] = []
    for s in swings:
        if out and out[-1].kind == s.kind:
            prev = out[-1]
            better = s.price > prev.price if s.kind == "high" else s.price < prev.price
            if better:
                out[-1] = s
        else:
            out.append(s)
    return out


def swing_prices(swings: list[Swing], kind: str) -> np.ndarray:
    return np.array([s.price for s in swings if s.kind == kind])
