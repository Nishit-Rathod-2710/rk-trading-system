"""Client indicator checks on every automated entry (2 Dec 2026): EMA 9 / 36 / 200, MACD and RSI.

A buy needs, at the signal:
  1. Trend TF (last closed bar): close above EMA ``ema.trend`` (200) and EMA ``ema.fast`` (9) above EMA
     ``ema.slow`` (36). These are the ``ema_trend`` / ``ema_fast`` / ``ema_slow`` columns of ``add_indicators``.
  2. Entry TF (the signal bar): MACD histogram above 0 (momentum with the trade).
  3. Entry TF: RSI(14) between ``rsi.buy_min`` and ``rsi.buy_max`` (50 to 70: momentum up, not overbought).
A sell is the mirror image: close below EMA 200, EMA 9 below EMA 36, MACD histogram below 0, RSI 30 to 50.

The checks run after the strategy found a signal (London breakout, crossover, add-on), in the live pipeline and
in the backtester (``with_filters``), so both see the same rules.
"""

from __future__ import annotations

import math
from collections.abc import Callable

import pandas as pd

from fxbot.config import StrategyCfg
from fxbot.strategy.signal import CandidateSignal, RuleResult


def _num(row: pd.Series, col: str) -> float:
    v = row.get(col) if hasattr(row, "get") else None
    return float(v) if v is not None and not pd.isna(v) else math.nan


def check(direction: str, trend_df: pd.DataFrame, entry_df: pd.DataFrame,
          cfg: StrategyCfg) -> tuple[str | None, list[str]]:
    """(reject reason or None, reason lines for the signal). Off (``filters.enabled`` false) always passes."""
    f = cfg.filters
    if not f.enabled:
        return None, []
    is_long = direction == "buy"
    notes: list[str] = []
    if f.ema:
        if trend_df is None or not len(trend_df):
            return "indicators: no trend bars", notes
        t = trend_df.iloc[-1]
        close, fast, slow, trend = (_num(t, c) for c in ("close", "ema_fast", "ema_slow", "ema_trend"))
        if any(math.isnan(x) for x in (close, fast, slow, trend)):
            return "indicators: EMA not ready", notes
        e = cfg.ema
        if is_long and not (close > trend and fast > slow):
            return (f"indicators: no uptrend (close {close:.2f} vs EMA{e.trend} {trend:.2f}, EMA{e.fast} "
                    f"{fast:.2f} vs EMA{e.slow} {slow:.2f})"), notes
        if not is_long and not (close < trend and fast < slow):
            return (f"indicators: no downtrend (close {close:.2f} vs EMA{e.trend} {trend:.2f}, EMA{e.fast} "
                    f"{fast:.2f} vs EMA{e.slow} {slow:.2f})"), notes
        notes.append(f"EMA{e.fast} {'above' if is_long else 'below'} EMA{e.slow}, close "
                     f"{'above' if is_long else 'below'} EMA{e.trend} (trend TF)")
    last = entry_df.iloc[-1]
    if f.macd:
        hist = _num(last, "macd_hist")
        if math.isnan(hist):
            return "indicators: MACD not ready", notes
        if (hist <= 0) if is_long else (hist >= 0):
            return f"indicators: MACD histogram {hist:+.2f} against the {direction}", notes
        notes.append(f"MACD histogram {hist:+.2f}")
    lo, hi = (f.rsi.buy_min, f.rsi.buy_max) if is_long else (100 - f.rsi.buy_max, 100 - f.rsi.buy_min)
    r = _num(last, "rsi")
    if math.isnan(r):
        return "indicators: RSI not ready", notes
    if not lo <= r <= hi:
        return f"indicators: RSI {r:.1f} outside {lo:g} to {hi:g} for a {direction}", notes
    notes.append(f"RSI({f.rsi.period}) {r:.1f} (band {lo:g} to {hi:g})")
    return None, notes


def apply(sig: CandidateSignal, trend_df: pd.DataFrame, entry_df: pd.DataFrame, cfg: StrategyCfg) -> str | None:
    """Check ``sig``; on a pass add the indicator readings to its reasons and return None, else the reject reason."""
    why, notes = check(sig.direction, trend_df, entry_df, cfg)
    if why is None and notes:
        sig.reasons.append("Indicators OK: " + "; ".join(notes))
        sig.checks["indicators"] = True
    return why


def apply_result(res: RuleResult, trend_df: pd.DataFrame, entry_df: pd.DataFrame, cfg: StrategyCfg) -> RuleResult:
    if res.signal is None:
        return res
    why = apply(res.signal, trend_df, entry_df, cfg)
    return res if why is None else RuleResult(None, why)


def with_filters(evaluator: Callable[..., RuleResult]) -> Callable[..., RuleResult]:
    """Wrap a backtest evaluator ``(symbol, trend_df, entry_df, cfg, entry_tf)`` with the indicator checks."""
    def run(symbol, trend_df, entry_df, cfg: StrategyCfg, entry_tf):
        return apply_result(evaluator(symbol, trend_df, entry_df, cfg, entry_tf), trend_df, entry_df, cfg)
    return run


__all__ = ["apply", "apply_result", "check", "with_filters"]
