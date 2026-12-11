"""Chart overlays for ``GET /api/bars`` (contract 5.9): EMAs, the Fibonacci leg the rule engine is watching,
S/R levels and trend lines, computed with the same indicator and rule helpers as the live strategy.

Pure pandas (no MT5 calls), so the web handler runs it in a worker thread and the trading loops never wait.
MT5 bar times are broker server times labelled UTC; everything here is converted to real UTC.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pandas as pd

from fxbot.config import Settings
from fxbot.indicators import add_indicators
from fxbot.indicators.core import ema
from fxbot.indicators.fibonacci import latest_leg
from fxbot.indicators.sr_levels import cluster_levels
from fxbot.indicators.swings import find_swings
from fxbot.indicators.trendlines import resistance_line, support_line
from fxbot.strategy.alignment import closed_trend_bars
from fxbot.strategy.rules import DEFAULT_PARAMS, trend_direction
from fxbot.timeutil import server_to_utc

from .views import iso

EMA_PERIODS = (9, 36, 200)  # client indicators (2 Dec 2026), same as strategy.ema
MAX_SR_LEVELS = 8


def _utc(ts) -> datetime:
    return server_to_utc(pd.Timestamp(ts).to_pydatetime())


def _t(ts) -> str:
    return iso(_utc(ts))


def candles_and_ema(full: pd.DataFrame, n: int) -> tuple[list[dict], dict[str, list[dict]]]:
    """The last ``n`` bars of ``full`` (which carries extra history for the EMA warm-up)."""
    window = full.iloc[-n:]
    times = [_t(ts) for ts in window.index]
    vol = window["tick_volume"] if "tick_volume" in window else pd.Series(0, index=window.index)
    candles = [{"time": t, "open": float(o), "high": float(h), "low": float(lo), "close": float(c),
                "volume": int(v)}
               for t, o, h, lo, c, v in zip(times, window["open"], window["high"], window["low"], window["close"],
                                            vol, strict=True)]
    out: dict[str, list[dict]] = {}
    start = len(full) - len(window)
    for period in EMA_PERIODS:
        series = ema(full["close"], period)
        out[str(period)] = [{"time": times[i], "value": round(float(series.iloc[start + i]), 5)}
                            for i in range(len(window)) if start + i >= period - 1]
    return candles, out


def fib_leg(entry_full: pd.DataFrame, trend_full: pd.DataFrame | None, s: Settings, symbol: str) -> dict | None:
    """The leg the rule engine is watching on the entry timeframe (closed bars only), or None."""
    cfg = s.strategy
    entry = add_indicators(entry_full, cfg)
    if len(entry) < cfg.fibonacci.swing_lookback + 2:
        return None
    direction = None
    if trend_full is not None and len(trend_full) > cfg.ema.trend:
        trend = closed_trend_bars(add_indicators(trend_full, cfg), entry.index[-1], s.timeframes.entry,
                                  s.timeframes.trend)
        if len(trend):
            direction = trend_direction(trend, cfg)
    window = entry.iloc[-cfg.fibonacci.swing_lookback:]
    atr = float(window["atr"].iloc[-1]) if pd.notna(window["atr"].iloc[-1]) else 0.0
    swings = find_swings(window, cfg.fibonacci.swing_strength)
    legs = []
    for d in ([direction] if direction else ["up", "down"]):
        leg = latest_leg(swings, d, min_size=DEFAULT_PARAMS.min_leg_atr * atr)
        if leg is not None:
            legs.append(leg)
    if not legs:
        return None
    leg = max(legs, key=lambda lg: lg.end.pos)  # no clear trend: the most recent leg
    ratios = sorted({0.0, *cfg.fibonacci.levels, DEFAULT_PARAMS.invalidation, 1.0})
    lo, hi = min(cfg.fibonacci.levels), max(cfg.fibonacci.levels)
    zone = sorted([leg.retracement(lo), leg.retracement(hi)])
    return {
        "leg_id": f"{symbol}:{leg.direction}:{leg.start.time.isoformat()}:{leg.end.time.isoformat()}",
        "direction": leg.direction,
        "start": {"time": _t(leg.start.time), "price": leg.start.price},
        "end": {"time": _t(leg.end.time), "price": leg.end.price},
        "levels": [{"ratio": r, "price": round(leg.retracement(r), 5)} for r in ratios],
        "zone": {"from_ratio": lo, "to_ratio": hi, "low": round(zone[0], 5), "high": round(zone[1], 5)},
    }


def levels_and_lines(full: pd.DataFrame, n: int, s: Settings) -> tuple[list[dict], list[dict]]:
    """S/R clusters (at least ``sr_min_touches`` swings) and the current support / resistance trend lines, from
    the swings of the shown bars."""
    cfg = s.strategy
    df = add_indicators(full, cfg).iloc[-n:]
    if len(df) < 2 * cfg.fibonacci.swing_strength + 2:
        return [], []
    atr = float(df["atr"].iloc[-1]) if pd.notna(df["atr"].iloc[-1]) else 0.0
    tol = DEFAULT_PARAMS.sr_tolerance_atr * atr
    swings = find_swings(df, cfg.fibonacci.swing_strength)
    last = float(df["close"].iloc[-1])
    levels = [lv for lv in cluster_levels(swings, tol) if lv.touches >= DEFAULT_PARAMS.sr_min_touches]
    levels = sorted(levels, key=lambda lv: abs(lv.price - last))[:MAX_SR_LEVELS]
    sr = [{"price": round(lv.price, 5), "kind": "support" if lv.price < last else "resistance",
           "strength": lv.touches} for lv in sorted(levels, key=lambda lv: -lv.price)]
    lines = []
    end_pos = len(df) - 1
    for line in (support_line(swings, tol), resistance_line(swings, tol)):
        if line is None:
            continue
        lines.append({"kind": line.kind, "from": {"time": _t(line.p1.time), "price": round(line.p1.price, 5)},
                      "to": {"time": _t(df.index[end_pos]), "price": round(line.value_at(end_pos), 5)}})
    return sr, lines


def bar_open(ts: datetime, candle_times: list[datetime]) -> datetime | None:
    """Open time of the candle that contains ``ts`` (None when outside the range)."""
    if not candle_times or ts < candle_times[0]:
        return None
    lo, hi = 0, len(candle_times) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if candle_times[mid] <= ts:
            lo = mid
        else:
            hi = mid - 1
    return candle_times[lo]


def to_utc_times(candles: list[dict]) -> list[datetime]:
    return [datetime.fromisoformat(c["time"].replace("Z", "+00:00")).astimezone(UTC) for c in candles]
