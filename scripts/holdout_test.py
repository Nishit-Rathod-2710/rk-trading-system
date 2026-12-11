"""Independent hold-out test of the H4:D1 + trend-strength hypothesis (written before seeing the data).

Origin: in the 2023-01 to 2025-09 in-sample research sweep (research_sweep.py), H4 entry / D1 trend with the
trend-strength filter (min_trend_slope_atr = 0.3) was profitable in 6 of 8 settings, but every setting had
fewer than 100 trades, so the pre-registered selection rule could not pick it. This tests the hypothesis on
2012-01-01 to 2022-01-01, data that no sweep has seen.

PRE-REGISTERED (committed before the hold-out data was downloaded or run):
  * test ALL 8 settings of the hypothesis (entry hours any / 07-17 x rule score 0.8 / 1.0 x min stop 1 / 2 ATR),
    slope filter 0.3, same fixed parts and costs as the sweep; research mode (kill switch not enforced)
  * PASS only if BOTH:
      1. the median profit factor of the 8 settings is above 1.10, and
      2. the in-sample favourite (07-17, score 1.0, min stop 1.0) has profit factor above 1.20 on at least 60 trades
  * otherwise FAIL. No re-tuning on this window.
Caveat: the news filter for 2012-2021 only has the approximate NFP events (the FOMC list starts in 2023).

Run:  .venv\\Scripts\\python.exe -u scripts\\holdout_test.py
"""

from __future__ import annotations

import itertools
import statistics
import sys
from datetime import date
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from research_sweep import UNIVERSE, configure  # noqa: E402

from fxbot.backtest.data import NEWS_DIR, load_bars, load_spec  # noqa: E402
from fxbot.backtest.engine import Backtester, SymbolData, trades_frame  # noqa: E402
from fxbot.backtest.metrics import summarize  # noqa: E402
from fxbot.config import PROJECT_ROOT, load_settings  # noqa: E402
from fxbot.indicators import add_indicators  # noqa: E402
from fxbot.news.calendar import BlackoutCalendar  # noqa: E402
from fxbot.news.history import historical_events  # noqa: E402

START, END = "2012-01-01", "2022-01-01"
FAVOURITE = {"entry_hours": "07-17", "min_trend_slope_atr": 0.3, "min_rule_score": 1.0, "min_sl_atr": 1.0}


def main() -> int:
    s, _ = load_settings()
    cols = ["open", "high", "low", "close", "tick_volume", "spread"]
    data = {}
    for sym in UNIVERSE:
        e, t = load_bars(sym, "H4"), load_bars(sym, "D1")
        if e.index[0] > pd.Timestamp("2011-06-01", tz="UTC"):
            print(f"{sym}: H4 history only from {e.index[0].date()}, skipped")
            continue
        data[sym] = SymbolData(load_spec(sym), add_indicators(e[cols], s.strategy), add_indicators(t[cols], s.strategy))
    cal = BlackoutCalendar(historical_events(date(2011, 1, 1), date(2022, 1, 31), NEWS_DIR)[0], s.news)
    print(f"hold-out {START} to {END}, {len(data)} symbols: {', '.join(data)}")

    rows = []
    for hours, score, msl in itertools.product(["any", "07-17"], [0.8, 1.0], [1.0, 2.0]):
        p = {"entry_hours": hours, "min_trend_slope_atr": 0.3, "min_rule_score": score, "min_sl_atr": msl}
        cfg = configure(s, "H4:D1", p)
        r = Backtester(cfg, data, cal, "holdout", None, pd.Timestamp(START, tz="UTC"), pd.Timestamp(END, tz="UTC"),
                       enforce_kill_switch=False).run()
        tf = trades_frame(r.trades)
        m = summarize(tf, r.equity, r.initial_balance)
        row = p | {k: m.get(k) for k in ("trades", "win_rate", "profit_factor", "expectancy_r", "return_pct",
                                         "max_drawdown_pct")}
        rows.append(row)
        print(f"  {hours:5} score {score} minSL {msl}: n={m['trades']:4} PF={m.get('profit_factor') or 0:.2f} "
              f"exp={m.get('expectancy_r') or 0:+.3f}R ret={m.get('return_pct', 0):+.1f}% "
              f"maxDD={m.get('max_drawdown_pct', 0):.1f}%")

    df = pd.DataFrame(rows)
    out = PROJECT_ROOT / "reports" / "holdout_H4_D1_slope.csv"
    df.to_csv(out, index=False)
    median_pf = statistics.median(x if x == x else 0.0 for x in df["profit_factor"].fillna(0))
    fav = df[(df.entry_hours == FAVOURITE["entry_hours"]) & (df.min_rule_score == FAVOURITE["min_rule_score"])
             & (df.min_sl_atr == FAVOURITE["min_sl_atr"])].iloc[0]
    c1 = median_pf > 1.10
    c2 = (fav["profit_factor"] or 0) > 1.20 and fav["trades"] >= 60
    print(f"\ncriterion 1: median PF {median_pf:.2f} > 1.10 -> {'PASS' if c1 else 'FAIL'}")
    print(f"criterion 2: favourite PF {fav['profit_factor']:.2f} on {int(fav['trades'])} trades "
          f"(need > 1.20 on >= 60) -> {'PASS' if c2 else 'FAIL'}")
    print(f"VERDICT: {'PASS' if c1 and c2 else 'FAIL'}   ({out})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
