"""Entry at the retest (client point 5, 2 Dec 2026).

The London breakout and the crossover used to enter at the close of the breakout / cross bar. With
``strategy.retest.enabled`` that bar only arms a setup. The trade is entered at the first later bar that:
  * comes back to the broken level: its low (buy) is at most ``touch_atr`` ATR above the level, or its high (sell)
    at most ``touch_atr`` ATR below it, and
  * closes back beyond the level in the trade's direction, as a bar of that colour (buy: close above the level
    and above the open; sell: the mirror image).
The setup is dropped after ``max_bars`` entry bars, when a bar closes more than ``touch_atr`` ATR through the level
(the breakout failed), when a new raw signal replaces it, or (London) when the London window or the day ends.

Levels: London = the broken side of the Asian range. Crossover = the fast EMA of the pair (EMA 9), the line price
pulls back to after the cross.

``retest_masks`` is one bar-by-bar pass, used by both the live pipeline and the backtester, so the two agree.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from fxbot.config import RetestCfg, StrategyCfg
from fxbot.strategy.research_rules import ASIA_END_HOUR, LondonParams, _atr_ok, _signal, london_masks
from fxbot.strategy.rules import trend_direction
from fxbot.strategy.s5_rules import S5Params, s5_masks
from fxbot.strategy.signal import RuleResult


def retest_masks(e: pd.DataFrame, raw_long: np.ndarray, raw_short: np.ndarray, lvl_long: np.ndarray,
                 lvl_short: np.ndarray, p: RetestCfg, allowed: np.ndarray | None = None,
                 group: np.ndarray | None = None,
                 armed: dict | None = None) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(retest buy entries, retest sell entries, index of the raw signal bar each entry came from, else -1).
    ``allowed``: bars on which a retest entry may happen (others end the setup). ``group``: a setup ends when the
    group changes (London: the UTC day). ``armed``: filled with ``side`` (1 / -1) and ``src`` (raw signal bar) when
    a setup is still waiting for its retest after the last bar (display only, see ``core/pending.py``)."""
    n = len(e)
    o, h, lo, c = (e[k].to_numpy(dtype=float) for k in ("open", "high", "low", "close"))
    atr = e["atr"].to_numpy(dtype=float)
    lg, sh, src = np.zeros(n, dtype=bool), np.zeros(n, dtype=bool), np.full(n, -1)
    side, s = 0, -1
    for i in range(n):
        if raw_long[i] or raw_short[i]:
            side, s = (1 if raw_long[i] else -1), i
            continue
        if side == 0:
            continue
        if i - s > p.max_bars or (allowed is not None and not allowed[i]) or \
                (group is not None and group[i] != group[s]):
            side = 0
            continue
        a = atr[i]
        lvl = lvl_long[i] if side == 1 else lvl_short[i]
        if not a > 0 or math.isnan(lvl):
            continue
        band = p.touch_atr * a
        if side == 1:
            if lo[i] <= lvl + band and c[i] > lvl and c[i] > o[i]:
                lg[i], src[i], side = True, s, 0
            elif c[i] < lvl - band:
                side = 0
        else:
            if h[i] >= lvl - band and c[i] < lvl and c[i] < o[i]:
                sh[i], src[i], side = True, s, 0
            elif c[i] > lvl + band:
                side = 0
    if armed is not None and side:
        armed.update(side=side, src=s)
    return lg, sh, src


def _time(idx, i: int) -> str:
    return pd.Timestamp(idx[i]).strftime("%H:%M")


# London breakout ------------------------------------------------------------------------------------------------
def london_leg(symbol: str, utc_day: str, side: str) -> str:
    """One London decision per day and direction (``side``: up | down)."""
    return f"{symbol}:london:{utc_day}:{side}"


def london_retest_masks(e: pd.DataFrame, params: LondonParams, rt: RetestCfg, armed: dict | None = None):
    """``e`` has ``london_columns``. Retest entries inside the London window of the breakout's own day."""
    raw_l, raw_s = london_masks(e, params)
    h = e["utc_hour"].to_numpy(dtype=float)
    allowed = (h >= ASIA_END_HOUR) & (h < params.end_hour)
    return retest_masks(e, raw_l, raw_s, e["asia_hi"].to_numpy(dtype=float), e["asia_lo"].to_numpy(dtype=float),
                        rt, allowed, e["utc_day"].to_numpy(), armed)


def london_retest_prefilter(e: pd.DataFrame, params: LondonParams, rt: RetestCfg) -> np.ndarray:
    lg, sh, _ = london_retest_masks(e, params, rt)
    return lg | sh


def london_retest_evaluate(symbol, trend_df, entry_df, cfg: StrategyCfg, entry_tf="M15",
                           params: LondonParams = LondonParams()) -> RuleResult:  # noqa: B008
    """London breakout entered at the retest of the broken Asian range side. ``entry_df`` has ``london_columns``.
    Stop at the other side of the range (or its middle), target ``tp_r`` R from the retest entry."""
    rt = cfg.retest
    if len(entry_df) < rt.max_bars + 3 or (params.trend == "trend" and len(trend_df) < cfg.ema.trend):
        return RuleResult(None, "not enough history")
    w = entry_df.iloc[-(rt.max_bars + 40):]
    last = w.iloc[-1]
    atr = _atr_ok(last)
    if atr is None:
        return RuleResult(None, "ATR not ready")
    lg, sh, src = london_retest_masks(w, params, rt)
    if not (lg[-1] or sh[-1]):
        return RuleResult(None, "no retest of the broken Asian range in the London window")
    is_long = bool(lg[-1])
    if params.trend == "trend" and trend_direction(trend_df, cfg) != ("up" if is_long else "down"):
        return RuleResult(None, "retest against the trend TF")
    sign = 1 if is_long else -1
    hi, lo = float(last["asia_hi"]), float(last["asia_lo"])
    entry = float(last["close"])
    sl = (lo if is_long else hi) if params.sl == "range" else (hi + lo) / 2
    risk = (entry - sl) * sign
    if risk <= 0:
        return RuleResult(None, "stop on the wrong side")
    tp = entry + sign * params.tp_r * risk
    d = "up" if is_long else "down"
    level = hi if is_long else lo
    return _signal(symbol, entry_tf, "buy" if is_long else "sell", w.index[-1], entry, sl, tp, atr,
                   [f"Broke {'above' if is_long else 'below'} the Asian range {lo:.2f} to {hi:.2f} at "
                    f"{_time(w.index, int(src[-1]))} server time",
                    f"Retest: came back to {level:.2f} and closed back {'above' if is_long else 'below'} it",
                    f"SL at range {params.sl}, TP {params.tp_r}R"],
                   london_leg(symbol, last["utc_day"], d),
                   {"asia_hi": hi, "asia_lo": lo, "retest": True, "retest_level": level})


# Crossover ------------------------------------------------------------------------------------------------------
def crossover_leg(symbol: str, src_day: str, side: str) -> str:
    """One crossover decision per day of the cross and direction (``side``: up | down)."""
    return f"{symbol}:s5cross:{src_day}:{side}"


def cross_bar_leg(symbol: str, name: str, cross_bar, side: str) -> str:
    """One decision per cross (``one_per_day: false``): ``cross_bar`` is the open time of the bar that crossed."""
    return f"{symbol}:{name}:{pd.Timestamp(cross_bar):%Y%m%d%H%M}:{side}"


def crossover_retest_masks(e: pd.DataFrame, params: S5Params, rt: RetestCfg, armed: dict | None = None):
    """``e`` has ``s5_columns``. Retest of the pair's fast EMA after the cross."""
    raw_l, raw_s = s5_masks(e, params)
    fast = e[f"cx_f_{params.pair}"].to_numpy(dtype=float)
    return retest_masks(e, raw_l, raw_s, fast, fast, rt, armed=armed)


def crossover_retest_evaluate(symbol, trend_df, entry_df, cfg: StrategyCfg, entry_tf="H1",
                              params: S5Params = S5Params("cross")) -> RuleResult:  # noqa: B008
    """EMA / SMA crossover entered at the retest of the fast EMA. Stop ``sl_atr`` ATR, target ``tp_r`` R."""
    rt = cfg.retest
    p = params
    if len(entry_df) < rt.max_bars + 3 or len(trend_df) < cfg.ema.trend:
        return RuleResult(None, "not enough history")
    w = entry_df.iloc[-(rt.max_bars + 40):]
    last = w.iloc[-1]
    atr = _atr_ok(last)
    if atr is None:
        return RuleResult(None, "ATR not ready")
    lg, sh, src = crossover_retest_masks(w, p, rt)
    if not (lg[-1] or sh[-1]):
        return RuleResult(None, "no retest of the fast EMA after a cross")
    is_long = bool(lg[-1])
    tdir = trend_direction(trend_df, cfg)
    if p.trend == "trend" and tdir != ("up" if is_long else "down"):
        return RuleResult(None, "against the trend TF")
    sign = 1 if is_long else -1
    entry = float(last["close"])
    sl = entry - sign * p.sl_atr * atr
    tp = entry + sign * p.tp_r * p.sl_atr * atr
    d = "up" if is_long else "down"
    fast = float(last[f"cx_f_{p.pair}"])
    src_day = str(w["utc_day"].iloc[int(src[-1])])
    return _signal(symbol, entry_tf, "buy" if is_long else "sell", w.index[-1], entry, sl, tp, atr,
                   [f"EMA/SMA {p.pair} cross {'up' if is_long else 'down'} at {_time(w.index, int(src[-1]))} "
                    "server time",
                    f"Retest: came back to the fast EMA {fast:.2f} and closed back {'above' if is_long else 'below'}"
                    " it", f"trend TF {tdir}", f"SL {p.sl_atr} ATR, TP {p.tp_r}R"],
                   crossover_leg(symbol, src_day, d), {"s5": "cross", "retest": True, "retest_level": fast,
                                                       "cross_bar": w.index[int(src[-1])].isoformat()})


def crossover_retest_prefilter(e: pd.DataFrame, params: S5Params, rt: RetestCfg) -> np.ndarray:
    lg, sh, _ = crossover_retest_masks(e, params, rt)
    return lg | sh


__all__ = ["cross_bar_leg", "crossover_leg", "crossover_retest_evaluate", "crossover_retest_masks",
           "crossover_retest_prefilter", "london_leg", "london_retest_evaluate", "london_retest_masks",
           "london_retest_prefilter", "retest_masks"]
