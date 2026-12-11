"""Breakout trend-following rules (research branch ``strategy/breakout``).

Long setup (shorts are the mirror image):
  1. Trend (trend TF, last closed bar): close above EMA trend and EMA fast above EMA slow
     (the same ``trend_direction`` as the pullback rules).
  2. Fresh breakout (entry TF, last closed bar): the close is above the highest high of the ``channel_bars``
     bars before it, and the previous bar's close was not above its own channel (first close beyond only).
  3. Supertrend on the entry TF agrees (client tip 5; also stops a Supertrend-flip exit firing at once).
SL: ``sl_atr`` ATR from the entry. TP: ``tp_r`` times the stop distance (a far target when the exit is a trailing
stop or a Supertrend flip). Exits beyond SL / TP come from ``trade_management`` (breakeven, trailing, flip, time).

A breakout trades through the recent highs by design, so the opposing S/R and trend-line context is left empty
and ``risk.verification`` skips those checks. Spread, stops level, reward:risk and news blackout still apply.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from fxbot.config import StrategyCfg
from fxbot.strategy.rules import trend_direction
from fxbot.strategy.signal import CandidateSignal, RuleResult


@dataclass(frozen=True)
class BreakoutParams:
    channel_bars: int = 20
    sl_atr: float = 2.0
    tp_r: float = 3.0


DEFAULT_PARAMS = BreakoutParams()


def channel_breaks(entry: pd.DataFrame, channel_bars: int) -> tuple[np.ndarray, np.ndarray]:
    """Per bar: fresh close above the prior ``channel_bars`` high (up) / below the prior low (down)."""
    hi = entry["high"].shift(1).rolling(channel_bars, min_periods=channel_bars).max()
    lo = entry["low"].shift(1).rolling(channel_bars, min_periods=channel_bars).min()
    c, pc = entry["close"], entry["close"].shift(1)
    up = (c > hi) & ~(pc > hi.shift(1))
    down = (c < lo) & ~(pc < lo.shift(1))
    return up.to_numpy(dtype=bool), down.to_numpy(dtype=bool)


def prefilter(entry: pd.DataFrame, trend_up: np.ndarray, trend_down: np.ndarray,
              params: BreakoutParams) -> np.ndarray:
    """Bars where ``evaluate`` can give a signal (necessary conditions only, so skipping the rest is exact)."""
    up, down = channel_breaks(entry, params.channel_bars)
    st = entry["st_dir"].to_numpy()
    return (trend_up & up & (st == 1)) | (trend_down & down & (st == -1))


def evaluate(
    symbol: str,
    trend_df: pd.DataFrame,
    entry_df: pd.DataFrame,
    cfg: StrategyCfg,
    entry_tf: str = "H1",
    params: BreakoutParams = DEFAULT_PARAMS,
) -> RuleResult:
    """Evaluate the last closed entry bar. Both frames must already contain ``add_indicators`` columns."""
    n_needed = params.channel_bars + 2
    if len(trend_df) < cfg.ema.trend or len(entry_df) < n_needed:
        return RuleResult(None, "not enough history")
    trend = trend_direction(trend_df, cfg)
    if trend is None:
        return RuleResult(None, "no clear trend on trend timeframe")
    is_long = trend == "up"
    sign = 1 if is_long else -1

    w = entry_df.iloc[-n_needed:]
    up, down = channel_breaks(w, params.channel_bars)
    last = w.iloc[-1]
    atr = float(last["atr"])
    if not atr or pd.isna(atr):
        return RuleResult(None, "ATR not ready")
    if not (up[-1] if is_long else down[-1]):
        return RuleResult(None, f"no fresh {params.channel_bars}-bar breakout {'up' if is_long else 'down'}")
    if int(last["st_dir"]) != sign:
        return RuleResult(None, "Supertrend disagrees")

    chan = w.iloc[-params.channel_bars - 1 : -1]
    level = float(chan["high"].max()) if is_long else float(chan["low"].min())
    entry = float(last["close"])
    sl = entry - sign * params.sl_atr * atr
    tp = entry + sign * params.tp_r * params.sl_atr * atr
    hist = float(last["macd_hist"]) if "macd_hist" in last else float("nan")
    reasons = [
        f"{'Up' if is_long else 'Down'}trend on trend TF (close vs EMA{cfg.ema.trend}, EMA{cfg.ema.fast}/"
        f"{cfg.ema.slow} stacked)",
        f"Close {entry:.2f} broke the {params.channel_bars}-bar {'high' if is_long else 'low'} {level:.2f}",
        "Supertrend agrees",
        f"SL {params.sl_atr} ATR, TP {params.tp_r}R",
    ]
    sig = CandidateSignal(
        symbol=symbol,
        timeframe=entry_tf,
        direction="buy" if is_long else "sell",
        bar_time=w.index[-1],
        entry=entry,
        sl=sl,
        tp=tp,
        atr=atr,
        rule_score=1.0,
        reasons=reasons,
        checks={"trend": trend, "breakout": True, "supertrend_agrees": True},
        context={
            "leg_id": f"{symbol}:breakout:{'up' if is_long else 'down'}:{w.index[-1].isoformat()}",
            "breakout_level": level,
            "channel_bars": params.channel_bars,
            "macd_hist": hist,
            "opposing_sr": None,
            "support_line": None,
            "resistance_line": None,
        },
    )
    return RuleResult(sig)


__all__ = ["BreakoutParams", "channel_breaks", "evaluate", "prefilter"]
