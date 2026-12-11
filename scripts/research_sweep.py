"""Strategy research: in-sample sweep over timeframe families, filters and stops (walk-forward discipline).

Families (entry TF / trend TF / max trade duration):
  M15:H1 (24 h), H1:H4 (96 h), H4:D1 (240 h)
Grid per family: entry window (any / 07-17 UTC) x trend-strength filter (off / 0.3 ATR) x
min rule score (0.8 / 1.0) x min stop (1.0 / 2.0 ATR). Fixed from the Phase 4 sweep: SL buffer 0.3 ATR,
TP at the 1.618 extension, no breakeven, no Supertrend-flip exit.

Pre-registered selection rule: highest in-sample expectancy among settings with >= --min-trades trades.
Only the winner is then run once out-of-sample (scripts\\run_backtest.py). This script never reads
out-of-sample data. Research mode: kill switch noted, not enforced. Costs: spread floors from config.

Workers run at below-normal priority and load only the timeframes of their family (the dev PC is short
on RAM). Results are appended per run to reports\\research_<family>.csv so a stopped sweep can resume.

Run:  .venv\\Scripts\\python.exe -u scripts\\research_sweep.py --family H1:H4 --workers 6
"""

from __future__ import annotations

import argparse
import itertools
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date

import pandas as pd

UNIVERSE = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "NZDUSD", "USDCHF", "EURJPY", "XAUUSD"]
FAMILIES = {"M15:H1": 24, "H1:H4": 96, "H4:D1": 240}
GRID = {
    "entry_hours": ["any", "07-17"],
    "min_trend_slope_atr": [0.0, 0.3],
    "min_rule_score": [0.8, 1.0],
    "min_sl_atr": [1.0, 2.0],
}
KEEP = ("trades", "win_rate", "profit_factor", "expectancy_r", "return_pct", "max_drawdown_pct", "sharpe",
        "avg_hours", "trades_per_week")

_DATA = None
_CAL = None


def _low_priority() -> None:
    if sys.platform == "win32":
        import ctypes

        BELOW_NORMAL = 0x00004000
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), BELOW_NORMAL)
    else:
        os.nice(10)


def _init(symbols, entry_tf, trend_tf):
    global _DATA, _CAL
    _low_priority()
    from fxbot.backtest.data import NEWS_DIR, load_bars, load_spec
    from fxbot.backtest.engine import SymbolData
    from fxbot.config import load_settings
    from fxbot.indicators import add_indicators
    from fxbot.news.calendar import BlackoutCalendar
    from fxbot.news.history import historical_events

    s, _ = load_settings()
    cols = ["open", "high", "low", "close", "tick_volume", "spread"]
    _DATA = {
        sym: SymbolData(load_spec(sym), add_indicators(load_bars(sym, entry_tf)[cols], s.strategy),
                        add_indicators(load_bars(sym, trend_tf)[cols], s.strategy))
        for sym in symbols
    }
    _CAL = BlackoutCalendar(historical_events(date(2022, 1, 1), date.today(), NEWS_DIR)[0], s.news)


def configure(s, family: str, p: dict):
    entry_tf, trend_tf = family.split(":")
    s = s.model_copy(deep=True)
    s.timeframes.entry, s.timeframes.trend = entry_tf, trend_tf
    s.trade_management.max_trade_duration_hours = FAMILIES[family]
    s.trade_management.breakeven_at_r = 100.0
    s.trade_management.exit_on_supertrend_flip = False
    s.strategy.sl_atr_buffer = 0.3
    s.strategy.fibonacci.extensions = [1.618]
    s.strategy.min_sl_atr = p["min_sl_atr"]
    s.strategy.min_rule_score = p["min_rule_score"]
    s.strategy.min_trend_slope_atr = p["min_trend_slope_atr"]
    if p["entry_hours"] == "any":
        s.risk.session.entry_utc_start = s.risk.session.entry_utc_end = None
    else:
        a, b = p["entry_hours"].split("-")
        s.risk.session.entry_utc_start, s.risk.session.entry_utc_end = int(a), int(b)
    return s


def _run(job):
    family, p, start, end = job
    from fxbot.backtest.engine import Backtester, trades_frame
    from fxbot.backtest.metrics import summarize
    from fxbot.config import load_settings

    s = configure(load_settings()[0], family, p)
    r = Backtester(s, _DATA, _CAL, "research", None, pd.Timestamp(start, tz="UTC"), pd.Timestamp(end, tz="UTC"),
                   enforce_kill_switch=False).run()
    tf = trades_frame(r.trades)
    m = summarize(tf, r.equity, r.initial_balance)
    row = {"family": family} | p | {k: m.get(k) for k in KEEP}
    for sym in _DATA:
        sub = tf[tf["symbol"] == sym] if len(tf) else tf
        row[f"{sym}_n"] = len(sub)
        row[f"{sym}_exp"] = round(float(sub["r"].mean()), 3) if len(sub) else None
    return row


def main() -> int:
    from fxbot.config import PROJECT_ROOT, load_settings

    s, _ = load_settings()
    ap = argparse.ArgumentParser()
    ap.add_argument("--family", required=True, choices=list(FAMILIES))
    ap.add_argument("--symbols", nargs="*", default=UNIVERSE)
    ap.add_argument("--start", default=s.backtest.start)
    ap.add_argument("--end", default="2025-09-01")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()

    entry_tf, trend_tf = args.family.split(":")
    out = PROJECT_ROOT / "reports" / f"research_{args.family.replace(':', '_')}.csv"
    out.parent.mkdir(exist_ok=True)
    done = pd.read_csv(out) if out.exists() else pd.DataFrame()
    keys = list(GRID)
    combos = [dict(zip(keys, v, strict=True)) for v in itertools.product(*GRID.values())]

    def seen(c):
        if done.empty:
            return False
        mask = pd.Series(True, index=done.index)
        for k, v in c.items():
            mask &= done[k].astype(str) == str(v)
        return bool(mask.any())

    todo = [c for c in combos if not seen(c)]
    print(f"{args.family}: {len(combos)} settings, {len(todo)} to run, in-sample {args.start} to {args.end}, "
          f"{len(args.symbols)} symbols, {args.workers} workers (below-normal priority)")
    t0 = time.time()
    with ProcessPoolExecutor(args.workers, initializer=_init, initargs=(args.symbols, entry_tf, trend_tf)) as pool:
        futs = [pool.submit(_run, (args.family, c, args.start, args.end)) for c in todo]
        for i, f in enumerate(as_completed(futs), 1):
            row = f.result()
            pd.DataFrame([row]).to_csv(out, mode="a", header=not out.exists(), index=False)
            print(f"  {i}/{len(todo)} ({time.time() - t0:.0f}s) exp={row['expectancy_r']} pf={row['profit_factor']} "
                  f"n={row['trades']} {', '.join(f'{k}={row[k]}' for k in keys)}")
    print(f"done in {time.time() - t0:.0f}s -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
