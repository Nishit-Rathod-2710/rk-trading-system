"""Information backtest (no gate): the rules before 2 Dec 2026 against the client precaution rules, for the London
breakout and the crossover, each run on its own on XAUUSD M15 entry / H1 trend.

  old     EMA 21 / 50 / 200 trend, entry on the breakout / cross bar, 5% risk, 15% day loss, 5 trades a day,
          no loss rules, breakeven at +1.5R
  client  config/settings.yaml as it is now: EMA 9 / 36 / 200 + MACD + RSI checks, entry at the retest, 2% risk,
          5% day loss (also a budget for open risk), 3 trades a day, 2 losses in a row stop the day, 5 losses a week
          stop the week, stop to entry + 0.2R at +1R then trailing

No Jev, no news blackout, no sentiment (they cannot be replayed), so live results will differ. Not a go / no-go
gate: it only shows how the client rules change trade count, win rate and drawdown.

Run (from the project folder):
  .venv\\Scripts\\python.exe -u scripts\\client_rules_backtest.py 2025-11-13 2026-11-13
"""

from __future__ import annotations

import functools
import sys

import pandas as pd

from fxbot.backtest.data import load_bars, load_spec
from fxbot.backtest.engine import Backtester, SymbolData, trades_frame
from fxbot.backtest.metrics import summarize
from fxbot.config import Settings, load_settings
from fxbot.indicators import add_indicators
from fxbot.strategy import filters
from fxbot.strategy import research_rules as rr
from fxbot.strategy import retest as rt
from fxbot.strategy import s5_rules as s5

COLS = ["open", "high", "low", "close", "tick_volume", "spread"]
KEYS = ["trades", "win_rate", "profit_factor", "expectancy_r", "net_profit", "max_drawdown_pct"]


def old_rules(s: Settings) -> Settings:
    s = s.model_copy(deep=True)
    st, r, tm = s.strategy, s.risk, s.trade_management
    st.ema.fast, st.ema.slow = 21, 50
    st.filters.enabled = st.retest.enabled = False
    r.risk_per_trade_pct, r.max_daily_loss_pct, r.max_trades_per_day, r.max_total_open_risk_pct = 5.0, 15.0, 5, 10.0
    r.max_losses_in_row_per_day = r.max_losses_per_week = None
    tm.lock_profit.enabled = False
    return s


def rule_set(s: Settings, kind: str, entry: pd.DataFrame):
    """(entry frame with the rule set's columns, evaluator, prefilter) for ``london`` or ``crossover``."""
    st = s.strategy
    if kind == "london":
        lc = st.london
        prm = rr.LondonParams(lc.trend, lc.sl, lc.tp_r, lc.end_hour)
        entry = rr.london_columns(entry)
        if st.retest.enabled:
            ev = functools.partial(rt.london_retest_evaluate, params=prm)
            return entry, ev, lambda e, u, d: rt.london_retest_prefilter(e, prm, st.retest)
        return entry, functools.partial(rr.london_evaluate, params=prm), \
            lambda e, u, d: rr.london_prefilter(e, u, d, prm)
    cx = st.crossover
    prm = s5.S5Params("cross", trend="trend" if cx.trend_filter else "none", sl_atr=cx.sl_atr, tp_r=cx.tp_r,
                      pair=cx.pair)
    entry = s5.s5_columns(entry)
    if st.retest.enabled:
        ev = functools.partial(rt.crossover_retest_evaluate, params=prm)
        return entry, ev, lambda e, u, d: rt.crossover_retest_prefilter(e, prm, st.retest)
    return entry, functools.partial(s5.s5_evaluate, params=prm), lambda e, u, d: s5.s5_prefilter(e, u, d, prm)


def run(s: Settings, kind: str, start: pd.Timestamp, end: pd.Timestamp) -> dict:
    entry = add_indicators(load_bars("XAUUSD", "M15")[COLS], s.strategy)
    trend = add_indicators(load_bars("XAUUSD", "H1")[COLS], s.strategy)
    entry, ev, pre = rule_set(s, kind, entry)
    data = {"XAUUSD": SymbolData(load_spec("XAUUSD"), entry, trend)}
    bt = Backtester(s, data, None, "none", None, start, end, enforce_kill_switch=False,
                    evaluator=filters.with_filters(ev), prefilter=pre)
    r = bt.run()
    m = summarize(trades_frame(r.trades), r.equity, r.initial_balance)
    m["per_week"] = len(r.trades) / ((end - start).days / 7)
    return m


def main() -> int:
    start, end = (pd.Timestamp(a, tz="UTC") for a in sys.argv[1:3])
    real, _ = load_settings()
    print(f"XAUUSD {start:%d %b %Y} to {end:%d %b %Y}, start balance {real.backtest.initial_balance:,.0f} USD")
    for kind in ("london", "crossover"):
        for name, s in (("old", old_rules(real)), ("client", real)):
            m = run(s, kind, start, end)
            vals = " ".join(f"{k}={m.get(k):.3f}" if isinstance(m.get(k), float) else f"{k}={m.get(k)}"
                            for k in [*KEYS, "per_week"])
            print(f"{kind:9} {name:6} {vals}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
