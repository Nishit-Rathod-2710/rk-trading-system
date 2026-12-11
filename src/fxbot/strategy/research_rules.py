"""Three research rule sets for gold (branch ``strategy/breakout``, pre-registered in
reports/s3_preregistration.md). Each has ``add_columns`` (extra columns on the entry frame, computed once on the
full history), ``prefilter`` (vectorised necessary conditions, so skipping the other bars is exact) and
``evaluate`` (same signature as ``rules.evaluate`` once its params are bound).

A. Buy-only trend (``trend_long``): long only, when the trend TF is up. A dip (a low at or under EMA fast or
   EMA slow within the last ``DIP_BARS`` bars) followed by the first close back above EMA fast.
B. Buy the dip / sell the rally (``dip_revert``): with the trend TF, RSI(2) on the entry TF first crosses under
   ``rsi_level`` (long) or over 100 - ``rsi_level`` (short). Fixed ATR stop and target, time exit.
C. London breakout (``london``): the Asian range is the high / low of the bars opening 00:00 to 06:45 UTC; between
   07:00 UTC and ``end_hour`` UTC the first M15 close beyond it is traded, optionally only with the H1 trend.
   Stop at the other side of the range or its middle, target ``tp_r`` R. One trade per direction per day.

None of these trade against S/R by design check, so the opposing S/R / trend-line context is left empty.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from fxbot.config import StrategyCfg
from fxbot.indicators.core import rma
from fxbot.strategy.rules import trend_direction
from fxbot.strategy.signal import CandidateSignal, RuleResult
from fxbot.timeutil import server_index_to_utc

DIP_BARS = 5
ASIA_END_HOUR = 7
MIN_ASIA_BARS = 20  # of 28 M15 bars; fewer (holidays, data gaps) means no range that day


def _signal(symbol, tf, direction, last_time, entry, sl, tp, atr, reasons, leg_id, extra=None) -> RuleResult:
    ctx = {"leg_id": leg_id, "opposing_sr": None, "support_line": None, "resistance_line": None} | (extra or {})
    return RuleResult(CandidateSignal(symbol=symbol, timeframe=tf, direction=direction, bar_time=last_time,
                                      entry=entry, sl=sl, tp=tp, atr=atr, rule_score=1.0, reasons=reasons,
                                      checks={"direction": direction}, context=ctx))


def _atr_ok(last) -> float | None:
    atr = float(last["atr"])
    return None if (not atr or pd.isna(atr)) else atr


# A. Buy-only trend ---------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class TrendLongParams:
    dip: str = "fast"  # fast | slow: which EMA the dip must touch
    sl_atr: float = 2.0
    tp_r: float = 3.0


def trend_long_masks(entry: pd.DataFrame, p: TrendLongParams) -> np.ndarray:
    ref = entry["ema_fast"] if p.dip == "fast" else entry["ema_slow"]
    touched = (entry["low"] <= ref).astype(float).rolling(DIP_BARS, min_periods=DIP_BARS).max() > 0
    reclaim = (entry["close"] > entry["ema_fast"]) & (entry["close"].shift(1) <= entry["ema_fast"].shift(1))
    return (touched & reclaim).to_numpy(dtype=bool)


def trend_long_prefilter(entry, up, down, p: TrendLongParams) -> np.ndarray:
    return up & trend_long_masks(entry, p)


def trend_long_evaluate(symbol, trend_df, entry_df, cfg: StrategyCfg, entry_tf="H4",
                        params: TrendLongParams = TrendLongParams()) -> RuleResult:  # noqa: B008
    if len(trend_df) < cfg.ema.trend or len(entry_df) < DIP_BARS + 2:
        return RuleResult(None, "not enough history")
    if trend_direction(trend_df, cfg) != "up":
        return RuleResult(None, "trend TF not up (buy-only)")
    w = entry_df.iloc[-(DIP_BARS + 2):]
    last = w.iloc[-1]
    atr = _atr_ok(last)
    if atr is None:
        return RuleResult(None, "ATR not ready")
    if not trend_long_masks(w, params)[-1]:
        return RuleResult(None, f"no dip to EMA {params.dip} and reclaim of EMA{cfg.ema.fast}")
    entry = float(last["close"])
    sl = entry - params.sl_atr * atr
    tp = entry + params.tp_r * params.sl_atr * atr
    return _signal(symbol, entry_tf, "buy", w.index[-1], entry, sl, tp, atr,
                   ["Uptrend on trend TF", f"Dip to EMA {params.dip}, close back above EMA{cfg.ema.fast}",
                    f"SL {params.sl_atr} ATR, TP {params.tp_r}R"],
                   f"{symbol}:trend_long:{w.index[-1].isoformat()}")


# B. Buy the dip / sell the rally -------------------------------------------------------------------------------
@dataclass(frozen=True)
class DipParams:
    rsi_level: float = 10.0
    sl_atr: float = 2.0
    tp_atr: float = 1.0


def rsi(close: pd.Series, period: int = 2) -> pd.Series:
    d = close.diff()
    up, down = rma(d.clip(lower=0), period), rma(-d.clip(upper=0), period)
    out = 100 - 100 / (1 + up / down)
    return out.where(down != 0, 100.0)


def dip_columns(entry: pd.DataFrame) -> pd.DataFrame:
    out = entry.copy()
    out["rsi2"] = rsi(out["close"], 2)
    return out


def dip_masks(entry: pd.DataFrame, p: DipParams) -> tuple[np.ndarray, np.ndarray]:
    r, pr = entry["rsi2"], entry["rsi2"].shift(1)
    lo, hi = p.rsi_level, 100 - p.rsi_level
    return ((r < lo) & (pr >= lo)).to_numpy(dtype=bool), ((r > hi) & (pr <= hi)).to_numpy(dtype=bool)


def dip_prefilter(entry, up, down, p: DipParams) -> np.ndarray:
    lg, sh = dip_masks(entry, p)
    return (up & lg) | (down & sh)


def dip_evaluate(symbol, trend_df, entry_df, cfg: StrategyCfg, entry_tf="H1",
                 params: DipParams = DipParams()) -> RuleResult:  # noqa: B008
    if len(trend_df) < cfg.ema.trend or len(entry_df) < 3:
        return RuleResult(None, "not enough history")
    trend = trend_direction(trend_df, cfg)
    if trend is None:
        return RuleResult(None, "no clear trend on trend timeframe")
    w = entry_df.iloc[-3:]
    last = w.iloc[-1]
    atr = _atr_ok(last)
    if atr is None:
        return RuleResult(None, "ATR not ready")
    lg, sh = dip_masks(w, params)
    is_long = trend == "up"
    if not (lg[-1] if is_long else sh[-1]):
        return RuleResult(None, f"no RSI(2) {'dip' if is_long else 'rally'} cross")
    sign = 1 if is_long else -1
    entry = float(last["close"])
    sl = entry - sign * params.sl_atr * atr
    tp = entry + sign * params.tp_atr * atr
    return _signal(symbol, entry_tf, "buy" if is_long else "sell", w.index[-1], entry, sl, tp, atr,
                   [f"{'Up' if is_long else 'Down'}trend on trend TF",
                    f"RSI(2) {float(last['rsi2']):.1f} crossed {'under' if is_long else 'over'} "
                    f"{params.rsi_level if is_long else 100 - params.rsi_level}",
                    f"SL {params.sl_atr} ATR, TP {params.tp_atr} ATR"],
                   f"{symbol}:dip:{w.index[-1].isoformat()}")


# C. London breakout --------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class LondonParams:
    trend: str = "none"  # none | trend: trade only with the trend TF
    sl: str = "range"  # range (other side) | mid (middle of the range)
    tp_r: float = 1.5
    end_hour: int = 10  # last UTC hour (exclusive) in which a bar may open and signal


def london_columns(entry: pd.DataFrame) -> pd.DataFrame:
    """Asian range per UTC day (known from 07:00 UTC), and each bar's UTC open hour and date."""
    out = entry.copy()
    utc = server_index_to_utc(out.index)
    hour = pd.Series(utc.hour + utc.minute / 60, index=out.index)
    day = pd.Series(utc.normalize(), index=out.index)
    asia = hour < ASIA_END_HOUR
    g = out[asia.to_numpy()].groupby(day[asia].to_numpy())
    stats = pd.DataFrame({"hi": g["high"].max(), "lo": g["low"].min(), "n": g["high"].size()})
    stats = stats[stats["n"] >= MIN_ASIA_BARS]
    out["asia_hi"] = day.map(stats["hi"]).where(~asia).to_numpy()
    out["asia_lo"] = day.map(stats["lo"]).where(~asia).to_numpy()
    out["utc_hour"] = hour.to_numpy()
    out["utc_day"] = day.dt.strftime("%Y-%m-%d").to_numpy()
    return out


def london_masks(entry: pd.DataFrame, p: LondonParams) -> tuple[np.ndarray, np.ndarray]:
    h = entry["utc_hour"]
    window = (h >= ASIA_END_HOUR) & (h < p.end_hour)
    same_day = entry["utc_day"] == entry["utc_day"].shift(1)
    c, pc = entry["close"], entry["close"].shift(1)
    hi, lo = entry["asia_hi"], entry["asia_lo"]
    first_up = (c > hi) & ~(same_day & (pc > hi))
    first_dn = (c < lo) & ~(same_day & (pc < lo))
    return (window & first_up).to_numpy(dtype=bool), (window & first_dn).to_numpy(dtype=bool)


def london_prefilter(entry, up, down, p: LondonParams) -> np.ndarray:
    lg, sh = london_masks(entry, p)
    if p.trend == "trend":
        return (up & lg) | (down & sh)
    return lg | sh


def london_evaluate(symbol, trend_df, entry_df, cfg: StrategyCfg, entry_tf="M15",
                    params: LondonParams = LondonParams()) -> RuleResult:  # noqa: B008
    if len(entry_df) < 3 or (params.trend == "trend" and len(trend_df) < cfg.ema.trend):
        return RuleResult(None, "not enough history")
    w = entry_df.iloc[-3:]
    last = w.iloc[-1]
    atr = _atr_ok(last)
    if atr is None:
        return RuleResult(None, "ATR not ready")
    lg, sh = london_masks(w, params)
    if lg[-1]:
        is_long = True
    elif sh[-1]:
        is_long = False
    else:
        return RuleResult(None, "no first close beyond the Asian range in the London window")
    if params.trend == "trend":
        t = trend_direction(trend_df, cfg)
        if t != ("up" if is_long else "down"):
            return RuleResult(None, "breakout against the trend TF")
    sign = 1 if is_long else -1
    hi, lo = float(last["asia_hi"]), float(last["asia_lo"])
    entry = float(last["close"])
    sl = (lo if is_long else hi) if params.sl == "range" else (hi + lo) / 2
    risk = (entry - sl) * sign
    if risk <= 0:
        return RuleResult(None, "stop on the wrong side")
    tp = entry + sign * params.tp_r * risk
    d = "up" if is_long else "down"
    return _signal(symbol, entry_tf, "buy" if is_long else "sell", w.index[-1], entry, sl, tp, atr,
                   [f"First close {'above' if is_long else 'below'} the Asian range {lo:.2f} to {hi:.2f}",
                    f"SL at range {params.sl}, TP {params.tp_r}R"],
                   f"{symbol}:london:{last['utc_day']}:{d}", {"asia_hi": hi, "asia_lo": lo})


__all__ = [
    "DipParams", "LondonParams", "TrendLongParams", "dip_columns", "dip_evaluate", "dip_prefilter",
    "london_columns", "london_evaluate", "london_prefilter", "rsi", "trend_long_evaluate", "trend_long_prefilter",
]
