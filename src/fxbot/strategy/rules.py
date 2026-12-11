"""Rule engine: EMA + Fibonacci primary rules, Supertrend / MACD / volume as safety checks.

Long setup (shorts are the mirror image):
  1. Trend (trend TF, last closed bar): close above EMA trend, EMA fast above EMA slow.
  2. Fibonacci: the latest completed up-leg on the entry TF is at least ``min_leg_atr`` ATR long,
     and price has pulled back into the retracement zone (between the smallest and largest
     configured levels) without breaking the ``invalidation`` level (0.786).
  3. Trigger: the last closed entry bar is a bullish candle that closes above EMA fast, with the
     pullback low inside the zone within the last ``touch_bars`` bars.
  Safety checks, each worth 0.2 on top of a 0.4 base for the primary rules:
     Supertrend direction agrees, MACD histogram agrees (positive or rising),
     volume ratio at or above ``min_ratio``.
SL: beyond the pullback extreme by ``cfg.sl_atr_buffer`` ATR (at least ``cfg.min_sl_atr`` ATR away).
TP: the 1st Fibonacci extension, pulled in before a strong opposing S/R level if one is in the way.
"""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from fxbot.config import StrategyCfg
from fxbot.indicators.fibonacci import latest_leg
from fxbot.indicators.sr_levels import cluster_levels, nearest_above, nearest_below
from fxbot.indicators.swings import find_swings
from fxbot.indicators.trendlines import resistance_line, support_line
from fxbot.strategy.signal import CandidateSignal, RuleResult

PRIMARY_BASE = 0.4
SAFETY_WEIGHT = 0.2


@dataclass(frozen=True)
class RuleParams:
    min_leg_atr: float = 1.5
    invalidation: float = 0.786
    zone_tolerance: float = 0.06  # how far past the deepest configured level still counts as "in the zone"
    touch_bars: int = 3
    max_bars_since_leg: int = 40
    sr_tolerance_atr: float = 0.3
    sr_min_touches: int = 2
    tp_sr_buffer_atr: float = 0.1


DEFAULT_PARAMS = RuleParams()


def trend_direction(trend_df: pd.DataFrame, cfg: StrategyCfg | None = None) -> str | None:
    """Trend on the trend timeframe. With ``cfg.min_trend_slope_atr`` > 0, the EMA trend line must also
    have moved at least that many ATR over the last ``cfg.trend_slope_bars`` bars (trend-strength filter)."""
    last = trend_df.iloc[-1]
    if last["close"] > last["ema_trend"] and last["ema_fast"] > last["ema_slow"]:
        direction = "up"
    elif last["close"] < last["ema_trend"] and last["ema_fast"] < last["ema_slow"]:
        direction = "down"
    else:
        return None
    if cfg is not None and cfg.min_trend_slope_atr > 0:
        n = cfg.trend_slope_bars
        if len(trend_df) <= n or not last.get("atr"):
            return None
        slope = (last["ema_trend"] - trend_df["ema_trend"].iloc[-1 - n]) / last["atr"]
        if (slope if direction == "up" else -slope) < cfg.min_trend_slope_atr:
            return None
    return direction


def evaluate(
    symbol: str,
    trend_df: pd.DataFrame,
    entry_df: pd.DataFrame,
    cfg: StrategyCfg,
    entry_tf: str = "M15",
    params: RuleParams = DEFAULT_PARAMS,
) -> RuleResult:
    """Evaluate the last closed bar. Both frames must already contain ``add_indicators`` columns."""
    if len(trend_df) < cfg.ema.trend or len(entry_df) < max(cfg.fibonacci.swing_lookback, cfg.ema.trend):
        return RuleResult(None, "not enough history")

    trend = trend_direction(trend_df, cfg)
    if trend is None:
        return RuleResult(None, "no clear trend on trend timeframe")
    is_long = trend == "up"
    sign = 1 if is_long else -1

    window = entry_df.iloc[-cfg.fibonacci.swing_lookback :]
    last = window.iloc[-1]
    atr = float(last["atr"])
    if not atr or pd.isna(atr):
        return RuleResult(None, "ATR not ready")

    swings = find_swings(window, cfg.fibonacci.swing_strength)
    leg = latest_leg(swings, "up" if is_long else "down", min_size=params.min_leg_atr * atr)
    if leg is None:
        return RuleResult(None, f"no valid {'up' if is_long else 'down'}-leg of {params.min_leg_atr} ATR")

    n = len(window)
    bars_since_leg = n - 1 - leg.end.pos
    if bars_since_leg > params.max_bars_since_leg:
        return RuleResult(None, "latest leg too old")

    after = window.iloc[leg.end.pos + 1 :]
    if after.empty:
        return RuleResult(None, "no pullback yet")
    extreme = float(after["low"].min()) if is_long else float(after["high"].max())
    deepest = leg.retracement_of(extreme)
    if deepest >= params.invalidation:
        return RuleResult(None, f"pullback broke the {params.invalidation} level", {"deepest": deepest})

    lo, hi = min(cfg.fibonacci.levels), max(cfg.fibonacci.levels)
    recent = window.iloc[-params.touch_bars :]
    touch_price = float(recent["low"].min()) if is_long else float(recent["high"].max())
    touch_ratio = leg.retracement_of(touch_price)
    if not lo <= touch_ratio <= hi + params.zone_tolerance:
        return RuleResult(None, "price not in the Fibonacci zone", {"touch_ratio": round(touch_ratio, 3)})
    zone_ratio = min(cfg.fibonacci.levels, key=lambda r: abs(r - min(touch_ratio, hi)))

    candle_ok = last["close"] > last["open"] if is_long else last["close"] < last["open"]
    ema_ok = last["close"] > last["ema_fast"] if is_long else last["close"] < last["ema_fast"]
    if not (candle_ok and ema_ok):
        return RuleResult(None, "no EMA rejection trigger yet")

    # Safety checks
    st_ok = int(last["st_dir"]) == sign
    hist_now, hist_prev = float(last["macd_hist"]), float(window["macd_hist"].iloc[-2])
    macd_ok = (hist_now > 0 or hist_now > hist_prev) if is_long else (hist_now < 0 or hist_now < hist_prev)
    vol_ok = bool(pd.notna(last["vol_ratio"]) and last["vol_ratio"] >= cfg.volume.min_ratio)
    score = PRIMARY_BASE + SAFETY_WEIGHT * sum([st_ok, macd_ok, vol_ok])

    # Levels
    entry = float(last["close"])
    sl_raw = extreme - sign * cfg.sl_atr_buffer * atr
    if abs(entry - sl_raw) < cfg.min_sl_atr * atr:
        sl_raw = entry - sign * cfg.min_sl_atr * atr
    sl = sl_raw

    tp = leg.extension(cfg.fibonacci.extensions[0])
    levels = cluster_levels(swings, params.sr_tolerance_atr * atr)
    opposing = (
        nearest_above(levels, entry, params.sr_min_touches)
        if is_long
        else nearest_below(levels, entry, params.sr_min_touches)
    )
    tp_note = f"TP at Fibonacci {cfg.fibonacci.extensions[0]} extension"
    if opposing is not None and (opposing.price - tp) * sign < 0:
        tp = opposing.price - sign * params.tp_sr_buffer_atr * atr
        tp_note = f"TP pulled in before S/R {opposing.price:.5f} ({opposing.touches} touches)"

    tol = params.sr_tolerance_atr * atr
    sup, res = support_line(swings, tol), resistance_line(swings, tol)

    reasons = [
        f"{'Up' if is_long else 'Down'}trend on trend TF (close vs EMA{cfg.ema.trend}, EMA{cfg.ema.fast}/"
        f"{cfg.ema.slow} stacked)",
        f"Pullback to Fibonacci {zone_ratio} zone of the last {'up' if is_long else 'down'}-leg "
        f"({touch_ratio:.3f} deep)",
        f"{'Bullish' if is_long else 'Bearish'} candle closed {'above' if is_long else 'below'} EMA{cfg.ema.fast}",
        f"Supertrend {'agrees' if st_ok else 'disagrees'}",
        f"MACD histogram {'agrees' if macd_ok else 'disagrees'}",
        f"Volume {'above' if vol_ok else 'below'} average (ratio {float(last['vol_ratio']):.2f})",
        tp_note,
    ]
    checks = {
        "trend": trend,
        "fib_zone": zone_ratio,
        "fib_depth": round(touch_ratio, 3),
        "ema_trigger": True,
        "supertrend_agrees": st_ok,
        "macd_agrees": macd_ok,
        "volume_above_avg": vol_ok,
    }
    context = {
        "leg_start": leg.start.price,
        "leg_end": leg.end.price,
        "leg_size_atr": round(leg.size / atr, 2),
        # Identifies the setup: the orchestrator allows one decision per leg, so a skipped
        # setup does not re-fire on every following bar.
        "leg_id": f"{symbol}:{'up' if is_long else 'down'}:{leg.start.time.isoformat()}:{leg.end.time.isoformat()}",
        "bars_since_leg": bars_since_leg,
        "opposing_sr": opposing.price if opposing else None,
        "opposing_sr_touches": opposing.touches if opposing else 0,
        "support_line": sup.value_at(n - 1) if sup else None,
        "resistance_line": res.value_at(n - 1) if res else None,
        "support_line_touches": sup.touches if sup else 0,
        "resistance_line_touches": res.touches if res else 0,
        "vol_ratio": float(last["vol_ratio"]) if pd.notna(last["vol_ratio"]) else None,
        "macd_hist": hist_now,
    }
    sig = CandidateSignal(
        symbol=symbol,
        timeframe=entry_tf,
        direction="buy" if is_long else "sell",
        bar_time=window.index[-1],
        entry=entry,
        sl=sl,
        tp=float(tp),
        atr=atr,
        rule_score=round(score, 2),
        reasons=reasons,
        checks=checks,
        context=context,
    )
    if score < cfg.min_rule_score:
        return RuleResult(None, f"rule score {score:.2f} below {cfg.min_rule_score}", {"signal": sig})
    return RuleResult(sig)
