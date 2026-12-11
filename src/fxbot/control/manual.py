"""SL / TP for manual trades and test signals (moved from ``telegram/logic.py``; shared by every channel)."""

from __future__ import annotations

from dataclasses import dataclass

from fxbot.config import Settings
from fxbot.indicators import add_indicators
from fxbot.indicators.swings import find_swings


@dataclass
class ManualPlan:
    symbol: str
    direction: str
    entry: float
    sl: float
    tp: float
    atr: float


def manual_levels(entry_df, direction: str, price: float, s: Settings, reward_r: float = 2.0) -> ManualPlan | None:
    """SL beyond the most recent swing on the entry TF (at least 1.5 ATR), TP at ``reward_r`` R."""
    df = add_indicators(entry_df, s.strategy)
    atr = float(df["atr"].iloc[-1])
    if not atr:
        return None
    swings = find_swings(df.iloc[-s.strategy.fibonacci.swing_lookback:], s.strategy.fibonacci.swing_strength)
    sign = 1 if direction == "buy" else -1
    kind = "low" if sign == 1 else "high"
    extremes = [sw.price for sw in swings if sw.kind == kind and (price - sw.price) * sign > 0]
    dist = 1.5 * atr
    if extremes:
        nearest = max(extremes) if sign == 1 else min(extremes)
        dist = max(dist, abs(price - nearest) + 0.3 * atr)
    sl = price - sign * dist
    tp = price + sign * dist * reward_r
    return ManualPlan(df.attrs.get("symbol", ""), direction, price, sl, tp, atr)
