"""Build the compact state Jev sees for one candidate trade (shared by live and backtest).

Only pre-computed, relevant fields: Jev's documented weak spots include arithmetic, dates and
irrelevant context, so all calculations happen in code.
"""

from __future__ import annotations

from datetime import datetime

import pandas as pd

from fxbot.indicators.core import atr as atr_series
from fxbot.strategy.signal import CandidateSignal


def volatility_regime(atr: float, atr_median: float | None) -> str:
    if not atr_median:
        return "unknown"
    x = atr / atr_median
    if x < 0.7:
        return "low"
    if x < 1.3:
        return "normal"
    if x < 1.8:
        return "elevated"
    return "high"


def trading_session(now_utc: datetime) -> str:
    """Main gold session by UTC hour (Asia 21 to 07, London 07 to 12, overlap 12 to 16, New York 16 to 21)."""
    h = now_utc.hour
    if 7 <= h < 12:
        return "London"
    if 12 <= h < 16:
        return "London and New York overlap"
    if 16 <= h < 21:
        return "New York"
    return "Asia"


def daily_open(entry: pd.DataFrame) -> float | None:
    """Open of the current server day, from the entry bars (index in server time)."""
    if entry is None or entry.empty:
        return None
    days = entry.index.normalize()
    return float(entry["open"][days == days[-1]].iloc[0])


def atr_vs_20d(daily: pd.DataFrame | None, period: int = 14) -> float | None:
    """Current daily ATR divided by its average over the last 20 days (1.0 = normal)."""
    if daily is None or len(daily) < period + 20:
        return None
    a = atr_series(daily, period).dropna()
    if len(a) < 20 or not a.iloc[-20:].mean():
        return None
    return float(a.iloc[-1] / a.iloc[-20:].mean())


def gold_context(
    sig: CandidateSignal,
    now_utc: datetime,
    entry: pd.DataFrame | None = None,
    daily: pd.DataFrame | None = None,
    minutes_to_usd_event: int | None = None,
    sentiment: dict[str, float] | None = None,
    atr_period: int = 14,
) -> dict:
    """Extra gold fields for Jev, all pre-computed (Jev should not do arithmetic)."""
    opn = daily_open(entry) if entry is not None else None
    ratio = atr_vs_20d(daily, atr_period)
    s = sentiment or {}
    return {
        "session": trading_session(now_utc),
        # Positive = price already moved in the trade's direction since the daily open.
        "move_since_daily_open_in_ATR": round((sig.entry - opn) * sig.sign / sig.atr, 2) if opn and sig.atr else None,
        "daily_atr_vs_20_day_average": round(ratio, 2) if ratio is not None else None,
        "daily_volatility_regime": volatility_regime(ratio, 1.0) if ratio is not None else "unknown",
        "minutes_to_next_usd_high_impact_news": minutes_to_usd_event,
        "gold_sentiment": s.get("XAU", "not available"),
        "usd_sentiment": s.get("USD", "not available"),
    }


def build_snapshot(
    sig: CandidateSignal,
    spread_points: float,
    atr_median: float | None,
    minutes_to_next_high_impact: int | None,
    sentiment: dict[str, float] | None,
    recent_streak: str,
    extra: dict | None = None,
) -> dict:
    risk = sig.risk_distance or 1e-12
    ctx = sig.context

    def room(level):
        return None if level is None else round((level - sig.entry) * sig.sign / risk, 2)

    return {
        "symbol": sig.symbol,
        "direction": sig.direction,
        "rule_score": sig.rule_score,
        "checks": sig.checks,
        "reward_risk": round(sig.reward_risk, 2),
        "room_to_opposing_sr_in_R": room(ctx.get("opposing_sr")),
        "opposing_sr_touches": ctx.get("opposing_sr_touches", 0),
        "trend_line_support": bool(ctx.get("support_line" if sig.sign == 1 else "resistance_line")),
        "leg_size_atr": ctx.get("leg_size_atr"),
        "bars_since_leg_end": ctx.get("bars_since_leg"),
        "volatility_regime": volatility_regime(sig.atr, atr_median),
        "spread_points": round(spread_points, 1),
        "minutes_to_next_high_impact_news": minutes_to_next_high_impact,
        "currency_sentiment": sentiment if sentiment else "not available",
        "recent_streak": recent_streak,
        **(extra or {}),
    }


def tf_trend(df: pd.DataFrame) -> str:
    """Trend of one timeframe from its EMAs (``add_indicators`` columns): up, down or mixed."""
    if df is None or df.empty or "ema_trend" not in df:
        return "unknown"
    last = df.iloc[-1]
    if last["close"] > last["ema_trend"] and last["ema_fast"] > last["ema_slow"]:
        return "up"
    if last["close"] < last["ema_trend"] and last["ema_fast"] < last["ema_slow"]:
        return "down"
    return "mixed"
