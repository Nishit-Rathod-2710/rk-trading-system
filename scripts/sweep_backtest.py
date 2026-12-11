"""Phase 4: parameter sweep on the IN-SAMPLE window only (walk-forward discipline).

Pre-registered selection rule: highest in-sample expectancy (R per trade) among settings with
at least --min-trades trades. The winner is then run ONCE on the out-of-sample window with
scripts\\run_backtest.py; the sweep never looks at out-of-sample data.

Research mode (kill switch not enforced) and news filter on; no Jev (Jev is compared afterwards).

Run:  .venv\\Scripts\\python.exe scripts\\sweep_backtest.py [--end 2025-09-01] [--workers 10]
Writes reports\\sweep_insample.csv
"""

from __future__ import annotations

import argparse
import itertools
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import date

import pandas as pd

GRID = {
    "min_sl_atr": [0.5, 1.0, 1.5],
    "sl_atr_buffer": [0.3, 1.0],
    "min_rule_score": [0.8, 1.0],
    "tp_extension": [1.272, 1.618],
    "breakeven_at_r": [1.0, 100.0],  # 100 = effectively off
    "exit_on_supertrend_flip": [True, False],
}

_DATA = None
_CAL = None


def _init(symbols, start, end):
    global _DATA, _CAL
    from fxbot.backtest.data import NEWS_DIR, load_bars, load_spec
    from fxbot.backtest.engine import SymbolData
    from fxbot.config import load_settings
    from fxbot.indicators import add_indicators
    from fxbot.news.calendar import BlackoutCalendar
    from fxbot.news.history import historical_events

    s, _ = load_settings()
    _DATA = {
        sym: SymbolData(load_spec(sym), add_indicators(load_bars(sym, s.timeframes.entry), s.strategy),
                        add_indicators(load_bars(sym, s.timeframes.trend), s.strategy))
        for sym in symbols
    }
    _CAL = BlackoutCalendar(historical_events(date(2022, 1, 1), date.today(), NEWS_DIR)[0], s.news)


def _run(job):
    params, start, end = job
    from fxbot.backtest.engine import Backtester, trades_frame
    from fxbot.backtest.metrics import summarize
    from fxbot.config import load_settings

    s, _ = load_settings()
    s = s.model_copy(deep=True)
    s.strategy.min_sl_atr = params["min_sl_atr"]
    s.strategy.sl_atr_buffer = params["sl_atr_buffer"]
    s.strategy.min_rule_score = params["min_rule_score"]
    s.strategy.fibonacci.extensions = [params["tp_extension"]]
    s.trade_management.breakeven_at_r = params["breakeven_at_r"]
    s.trade_management.exit_on_supertrend_flip = params["exit_on_supertrend_flip"]
    r = Backtester(s, _DATA, _CAL, "sweep", None, pd.Timestamp(start, tz="UTC"), pd.Timestamp(end, tz="UTC"),
                   enforce_kill_switch=False).run()
    m = summarize(trades_frame(r.trades), r.equity, r.initial_balance)
    keep = ("trades", "win_rate", "profit_factor", "expectancy_r", "return_pct", "max_drawdown_pct", "sharpe",
            "avg_hours", "trades_per_week")
    return params | {k: m.get(k) for k in keep}


def main() -> int:
    from fxbot.config import PROJECT_ROOT, load_settings

    s, _ = load_settings()
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default=s.backtest.start)
    ap.add_argument("--end", default="2025-09-01")
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--min-trades", type=int, default=150)
    args = ap.parse_args()

    keys = list(GRID)
    combos = [dict(zip(keys, v, strict=True)) for v in itertools.product(*GRID.values())]
    print(f"{len(combos)} settings, in-sample {args.start} to {args.end}, {args.workers} workers")
    t0 = time.time()
    rows = []
    with ProcessPoolExecutor(args.workers, initializer=_init, initargs=(s.symbols, args.start, args.end)) as pool:
        for i, row in enumerate(pool.map(_run, [(c, args.start, args.end) for c in combos]), 1):
            rows.append(row)
            if i % 10 == 0:
                print(f"  {i}/{len(combos)} done ({time.time() - t0:.0f}s)")
    df = pd.DataFrame(rows).sort_values("expectancy_r", ascending=False)
    out = PROJECT_ROOT / "reports" / "sweep_insample.csv"
    out.parent.mkdir(exist_ok=True)
    df.to_csv(out, index=False)
    eligible = df[df["trades"] >= args.min_trades]
    pd.set_option("display.width", 200)
    print("\nTop 12 in-sample (eligible):")
    print(eligible.head(12).round(3).to_string(index=False))
    if len(eligible):
        print("\nSELECTED (pre-registered rule):", eligible.iloc[0][keys].to_dict())
    print(f"\nwrote {out} in {time.time() - t0:.0f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
