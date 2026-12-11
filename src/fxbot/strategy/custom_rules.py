"""Five custom session / level rule sets for gold on H1 (branch ``strategy/breakout``, pre-registered in
reports/s4_preregistration.md). Same contract as research_rules: ``custom_columns`` adds helper columns once on
the full history, ``*_prefilter`` gives the exact vectorised signal mask, ``*_evaluate`` mirrors it bar by bar.

All hours are the bar's UTC open hour. A "day" is a UTC calendar day.

D. Asian-range breakout on H1 (``asia``): range = high / low of the H1 bars opening 00:00 to 06:00 UTC (at least
   5 of 7 bars). First close beyond it in [07, 13) UTC.
E. New York range breakout (``ny``): range = high / low of the bars opening 12:00 and 13:00 UTC (both present).
   First close beyond it in [14, 19) UTC.
F. Prior-day breakout (``pday``): level = the previous UTC day's high / low (at least 18 bars). First close beyond
   it in [07, 17) UTC. Stop ``sl_atr`` ATR.
G. Narrow-range breakout (``nr``): only on days after an NR``n`` day (the previous day's range is the smallest of
   the last ``n`` days). First close beyond the previous day's high / low in [00, 20) UTC.
H. False-break fade (``fade``): in [07, 17) UTC the first bar whose high goes above the previous day's high but
   closes back below it is a sell (mirror for buys). Stop at the bar's extreme plus ``sl_buf`` ATR.

Optional filters: ``trend`` (only with the trend TF direction; for H: only fades in the trend direction) and
``vol`` (only when daily ATR(14) / close is above its 250-day median, known from the previous D1 close).
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from fxbot.config import StrategyCfg
from fxbot.strategy.research_rules import _atr_ok, _signal
from fxbot.strategy.rules import trend_direction
from fxbot.strategy.signal import RuleResult
from fxbot.timeutil import server_index_to_utc

VOL_ATR, VOL_LOOKBACK = 14, 250

# kind: (level hi col, level lo col, window start, window end)
LEVELS = {"asia": ("asia_hi", "asia_lo", 7, 13), "ny": ("ny_hi", "ny_lo", 14, 19),
          "pday": ("pd_hi", "pd_lo", 7, 17), "nr": ("pd_hi", "pd_lo", 0, 20), "fade": ("pd_hi", "pd_lo", 7, 17)}


@dataclass(frozen=True)
class CustomParams:
    kind: str = "asia"  # asia | ny | pday | nr | fade
    trend: str = "none"  # none | trend
    vol: str = "off"  # off | on
    sl: str = "range"  # range | mid (asia, ny, nr); "atr" for pday (uses sl_atr); "buf" for fade (uses sl_buf)
    tp_r: float = 1.5
    sl_atr: float = 2.0
    sl_buf: float = 0.5
    nr: int = 4


def _daily_vol_flag(entry: pd.DataFrame, d1: pd.DataFrame | None) -> np.ndarray:
    if d1 is None:
        return np.zeros(len(entry), dtype=bool)
    hi, lo, c = d1["high"], d1["low"], d1["close"]
    tr = pd.concat([hi - lo, (hi - c.shift()).abs(), (lo - c.shift()).abs()], axis=1).max(axis=1)
    ratio = tr.rolling(VOL_ATR).mean() / c
    flag = (ratio > ratio.rolling(VOL_LOOKBACK, min_periods=VOL_LOOKBACK).median()).astype(float)
    flag[ratio.rolling(VOL_LOOKBACK, min_periods=VOL_LOOKBACK).median().isna()] = np.nan
    known = pd.DataFrame({"t": d1.index + pd.Timedelta(days=1), "f": flag.to_numpy()})  # known at the D1 close
    left = pd.DataFrame({"t": entry.index})
    m = pd.merge_asof(left, known.sort_values("t"), on="t", direction="backward")
    return (m["f"] == 1.0).to_numpy()


def custom_columns(entry: pd.DataFrame, d1: pd.DataFrame | None = None, nr_values=(4, 7)) -> pd.DataFrame:
    """Session ranges, previous-day levels, NR flags, volatility regime, UTC hour and day (H1 entry frame)."""
    out = entry.copy()
    utc = server_index_to_utc(out.index)
    hour = pd.Series(utc.hour, index=out.index)
    day = pd.Series(utc.normalize(), index=out.index)

    def session(mask, min_bars, from_hour, prefix):
        g = out[mask.to_numpy()].groupby(day[mask].to_numpy())
        st = pd.DataFrame({"hi": g["high"].max(), "lo": g["low"].min(), "n": g["high"].size()})
        st = st[st["n"] >= min_bars]
        known = (hour >= from_hour).to_numpy()
        out[f"{prefix}_hi"] = np.where(known, day.map(st["hi"]).to_numpy(), np.nan)
        out[f"{prefix}_lo"] = np.where(known, day.map(st["lo"]).to_numpy(), np.nan)

    session(hour < 7, 5, 7, "asia")
    session((hour >= 12) & (hour < 14), 2, 14, "ny")

    g = out.groupby(day.to_numpy())
    days = pd.DataFrame({"hi": g["high"].max(), "lo": g["low"].min(), "n": g["high"].size()})
    days = days[days["n"] >= 18]
    rng = days["hi"] - days["lo"]
    prev = days.shift(1)
    # previous *available* UTC day (weekends / holidays skipped), only if it is at most 4 calendar days back
    gap_ok = (days.index.to_series().diff() <= pd.Timedelta(days=4)).to_numpy()
    pd_hi = prev["hi"].where(gap_ok)
    pd_lo = prev["lo"].where(gap_ok)
    out["pd_hi"] = day.map(pd_hi).to_numpy()
    out["pd_lo"] = day.map(pd_lo).to_numpy()
    for n in nr_values:
        is_nr = (rng <= rng.rolling(n, min_periods=n).min()) & rng.notna()
        flag = (is_nr.astype(float).shift(1).where(gap_ok) == 1.0)
        out[f"nr{n}"] = (day.map(flag.astype(float)) == 1.0).to_numpy()
    out["vol_hi"] = _daily_vol_flag(out, d1)
    out["utc_hour"] = hour.to_numpy()
    out["utc_day"] = day.dt.strftime("%Y-%m-%d").to_numpy()
    return out


def custom_masks(entry: pd.DataFrame, p: CustomParams) -> tuple[np.ndarray, np.ndarray]:
    hc, lc, h0, h1 = LEVELS[p.kind]
    h = entry["utc_hour"]
    window = (h >= h0) & (h < h1)
    if p.kind == "nr":
        window &= entry[f"nr{p.nr}"].astype(bool)
    if p.vol == "on":
        window &= entry["vol_hi"].astype(bool)
    hi, lo, c = entry[hc], entry[lc], entry["close"]
    if p.kind == "fade":
        lg = (entry["low"] < lo) & (c > lo)  # took out the previous low, closed back above: buy
        sh = (entry["high"] > hi) & (c < hi)
    else:
        same_day = entry["utc_day"] == entry["utc_day"].shift(1)
        pc = c.shift(1)
        lg = (c > hi) & ~(same_day & (pc > hi))
        sh = (c < lo) & ~(same_day & (pc < lo))
    return (window & lg).to_numpy(dtype=bool), (window & sh).to_numpy(dtype=bool)


def custom_prefilter(entry, up, down, p: CustomParams) -> np.ndarray:
    lg, sh = custom_masks(entry, p)
    if p.trend == "trend":
        return (up & lg) | (down & sh)
    return lg | sh


def custom_evaluate(symbol, trend_df, entry_df, cfg: StrategyCfg, entry_tf="H1",
                    params: CustomParams = CustomParams()) -> RuleResult:  # noqa: B008
    p = params
    if len(entry_df) < 3 or (p.trend == "trend" and len(trend_df) < cfg.ema.trend):
        return RuleResult(None, "not enough history")
    w = entry_df.iloc[-3:]
    last = w.iloc[-1]
    atr = _atr_ok(last)
    if atr is None:
        return RuleResult(None, "ATR not ready")
    lg, sh = custom_masks(w, p)
    if lg[-1]:
        is_long = True
    elif sh[-1]:
        is_long = False
    else:
        return RuleResult(None, f"no {p.kind} signal")
    if p.trend == "trend" and trend_direction(trend_df, cfg) != ("up" if is_long else "down"):
        return RuleResult(None, "against the trend TF")
    hc, lc, _, _ = LEVELS[p.kind]
    hi, lo = float(last[hc]), float(last[lc])
    sign = 1 if is_long else -1
    entry = float(last["close"])
    if p.kind == "fade":
        sl = float(last["low"]) - p.sl_buf * atr if is_long else float(last["high"]) + p.sl_buf * atr
    elif p.sl == "atr":
        sl = entry - sign * p.sl_atr * atr
    elif p.sl == "mid":
        sl = (hi + lo) / 2
    else:
        sl = lo if is_long else hi
    risk = (entry - sl) * sign
    if risk <= 0:
        return RuleResult(None, "stop on the wrong side")
    tp = entry + sign * p.tp_r * risk
    d = "up" if is_long else "down"
    what = "False break and close back inside" if p.kind == "fade" else "First close beyond"
    return _signal(symbol, entry_tf, "buy" if is_long else "sell", w.index[-1], entry, sl, tp, atr,
                   [f"{what} the {p.kind} level {lo:.2f} to {hi:.2f}", f"SL {p.sl}, TP {p.tp_r}R"],
                   f"{symbol}:{p.kind}:{last['utc_day']}:{d}", {"level_hi": hi, "level_lo": lo})


__all__ = ["CustomParams", "custom_columns", "custom_evaluate", "custom_prefilter"]
