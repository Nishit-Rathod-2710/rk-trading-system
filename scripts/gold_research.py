"""G2 gold research: in-sample sweep of the EMA + Fibonacci rules on XAUUSD, three timeframe families.

Everything here follows reports/g2_preregistration.md (written and hashed before any run): periods, fixed
settings, the 72-setting grid per family and the selection rule. This script only reads the IN-SAMPLE period of
each family; the out-of-sample and hold-out runs are in scripts/gold_holdout.py.

Base config is the frozen copy in reports/g2_config/, and every pre-registered value is also set explicitly in
``configure`` so later edits to config/settings.yaml cannot change the research.

Workers run at below-normal priority and load only their family's timeframes. Each finished run is appended to
reports/g2_insample_<family>.csv, so a stopped sweep resumes where it left off.

Run (from the project folder):
  .venv\\Scripts\\python.exe -u scripts\\gold_research.py --family all --workers 3
  .venv\\Scripts\\python.exe -u scripts\\gold_research.py --select      # apply the selection rule to the CSVs
"""

from __future__ import annotations

import argparse
import itertools
import math
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date
from datetime import time as dtime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# The venv has fxbot installed editable from another folder (see reports/g0_gold_discovery.md): use this repo's src.
sys.path.insert(0, str(ROOT / "src"))

import pandas as pd  # noqa: E402

SYMBOL = "XAUUSD"
CONFIG_DIR = ROOT / "reports" / "g2_config"
REPORTS = ROOT / "reports"
FAMILIES = {"M15:H1": 24, "H1:H4": 96, "H4:D1": 240}
PERIODS = {  # family -> (in-sample, out-of-sample, hold-out), [start, end) server time
    "M15:H1": (("2022-09-01", "2024-07-01"), ("2024-07-01", "2025-09-01"), ("2025-09-01", "2026-11-14")),
    "H1:H4": (("2014-01-01", "2021-01-01"), ("2021-01-01", "2026-11-14"), ("2009-12-01", "2014-01-01")),
    "H4:D1": (("2012-01-01", "2020-01-01"), ("2020-01-01", "2026-11-14"), ("2005-07-01", "2012-01-01")),
}
GRID = {  # order matters: it is the final tie-break of the selection rule
    "entry_hours": ["any", "07-17", "07-20"],
    "min_trend_slope_atr": [0.0, 0.3],
    "min_rule_score": [0.8, 1.0],
    "min_sl_atr": [1.0, 2.0],
    "min_sl_price": ["off", "5.0", "8.0"],  # USD; strings so CSV round trips are exact
}
MIN_TRADES_IS = 100
KEEP = ("trades", "win_rate", "profit_factor", "expectancy_r", "return_pct", "max_drawdown_pct", "sharpe",
        "avg_hours", "trades_per_week", "total_swap", "swap_per_trade", "swap_r_per_trade")

_DATA = None
_CAL = None


def combos() -> list[dict]:
    keys = list(GRID)
    return [dict(zip(keys, v, strict=True)) for v in itertools.product(*GRID.values())]


def csv_path(family: str) -> Path:
    return REPORTS / f"g2_insample_{family.replace(':', '_')}.csv"


def low_priority() -> None:
    if sys.platform == "win32":
        import ctypes

        below_normal = 0x00004000
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), below_normal)
    else:
        os.nice(10)


def base_settings():
    from fxbot.config import load_settings

    s, _ = load_settings(CONFIG_DIR)
    return s


def configure(s, family: str, p: dict):
    """The pre-registered fixed settings plus one grid point (reports/g2_preregistration.md, sections 3 and 4)."""
    from fxbot.config import CooldownCfg, SessionCfg

    entry_tf, trend_tf = family.split(":")
    s = s.model_copy(deep=True)
    s.symbols = [SYMBOL]
    s.timeframes.entry, s.timeframes.trend = entry_tf, trend_tf
    r = s.risk
    r.risk_per_trade_pct = 1.0
    r.max_open_positions = 5
    r.max_positions_per_symbol = 5
    r.max_trades_per_day = 5
    r.max_total_open_risk_pct = 3.0
    r.min_entry_spacing_atr = 1.0
    r.same_direction_only = True
    r.max_positions_per_currency = None
    r.max_daily_loss_pct = 3.0
    r.max_total_drawdown_pct = 10.0
    r.loss_streak_cooldown = CooldownCfg(losses=3, minutes=120)
    r.min_reward_risk = 1.5
    r.max_spread_atr = 0.10
    r.max_spread_price = 0.60
    r.max_spread_points = None
    if p["entry_hours"] == "any":
        a = b = None
    else:
        a, b = (int(x) for x in p["entry_hours"].split("-"))
    r.session = SessionCfg(daily_break_start=dtime(22, 55), daily_break_end=dtime(1, 15), rollover_start=None,
                           rollover_end=None, friday_cutoff_hour=21, monday_start_hour=1, entry_utc_start=a,
                           entry_utc_end=b)
    st = s.strategy
    st.ema.fast, st.ema.slow, st.ema.trend = 21, 50, 200
    st.fibonacci.levels = [0.382, 0.5, 0.618]
    st.fibonacci.extensions = [1.618]
    st.fibonacci.swing_lookback, st.fibonacci.swing_strength = 100, 3
    st.supertrend.period, st.supertrend.multiplier = 10, 3.0
    st.macd.fast, st.macd.slow, st.macd.signal = 12, 26, 9
    st.volume.ma_period, st.volume.min_ratio = 20, 1.0
    st.atr_period = 14
    st.trend_slope_bars = 10
    st.sl_atr_buffer = 0.3
    st.min_sl_atr = float(p["min_sl_atr"])
    st.min_rule_score = float(p["min_rule_score"])
    st.min_trend_slope_atr = float(p["min_trend_slope_atr"])
    st.min_sl_price = None if str(p["min_sl_price"]) == "off" else float(p["min_sl_price"])
    tm = s.trade_management
    tm.max_trade_duration_hours = FAMILIES[family]
    tm.breakeven_at_r = 100.0
    tm.trailing.enabled = False
    tm.exit_on_supertrend_flip = False
    bt = s.backtest
    bt.initial_balance = 100_000
    bt.commission_per_lot = 0.0
    bt.slippage_points = 2
    bt.spread_floor_points = {SYMBOL: 20}
    bt.swap_long_per_lot = {SYMBOL: -12.60}
    bt.swap_short_per_lot = {SYMBOL: -4.60}
    bt.swap_triple_weekday = 2
    bt.news_filter = True
    n = s.news
    n.blackout.high_minutes_before = n.blackout.high_minutes_after = 30
    n.blackout.medium = False
    n.blackout_currencies = ["USD"]
    n.always_avoid = ["FOMC", "Interest Rate", "Non-Farm", "CPI", "PCE", "GDP", "Fed Chair", "Powell"]
    return s


def load_family(family: str, strategy_cfg):
    from fxbot.backtest.data import load_bars, load_spec
    from fxbot.backtest.engine import SymbolData
    from fxbot.indicators import add_indicators

    entry_tf, trend_tf = family.split(":")
    cols = ["open", "high", "low", "close", "tick_volume", "spread"]
    return {SYMBOL: SymbolData(load_spec(SYMBOL), add_indicators(load_bars(SYMBOL, entry_tf)[cols], strategy_cfg),
                               add_indicators(load_bars(SYMBOL, trend_tf)[cols], strategy_cfg))}


def calendar(news_cfg):
    from fxbot.backtest.data import NEWS_DIR
    from fxbot.news.calendar import BlackoutCalendar
    from fxbot.news.history import historical_events

    events, src = historical_events(date(2004, 1, 1), date(2026, 12, 31), NEWS_DIR)
    return BlackoutCalendar(events, news_cfg), src


def run_one(s, data, cal, src: str, start: str, end: str, gate=None):
    from fxbot.backtest.engine import Backtester, trades_frame
    from fxbot.backtest.metrics import summarize

    bt = Backtester(s, data, cal, src, gate, pd.Timestamp(start, tz="UTC"), pd.Timestamp(end, tz="UTC"),
                    enforce_kill_switch=False)
    r = bt.run()
    tf = trades_frame(r.trades)
    m = summarize(tf, r.equity, r.initial_balance)
    m["kill_switch_would_fire"] = len(bt.would_halt)
    m["daily_loss_pauses"] = r.decisions.get("daily loss pause", 0)
    return r, tf, m


def _init(family: str):
    global _DATA, _CAL
    low_priority()
    s = configure(base_settings(), family, combos()[0])
    _DATA = load_family(family, s.strategy)  # indicator settings are fixed across the grid
    _CAL = calendar(s.news)


def _run(job):
    family, p = job
    start, end = PERIODS[family][0]
    s = configure(base_settings(), family, p)
    t0 = time.time()
    _, _, m = run_one(s, _DATA, _CAL[0], "approximate USD events (NFP all years, FOMC from 2023)", start, end)
    return {"family": family} | p | {k: m.get(k) for k in KEEP} | {
        "kill_switch_would_fire": m["kill_switch_would_fire"], "daily_loss_pauses": m["daily_loss_pauses"],
        "seconds": round(time.time() - t0)}


def _key(c) -> str:
    return "|".join(str(c[k]) for k in GRID)


def read_csv(family: str) -> pd.DataFrame:
    return pd.read_csv(csv_path(family), dtype={k: str for k in GRID})


def sweep(family: str, workers: int) -> None:
    out = csv_path(family)
    done = {_key(r) for _, r in read_csv(family).iterrows()} if out.exists() else set()
    todo = [c for c in combos() if _key(c) not in done]
    start, end = PERIODS[family][0]
    print(f"{family}: {len(combos())} settings, {len(todo)} to run, in-sample {start} to {end}, {workers} workers "
          f"(below-normal priority)", flush=True)
    if not todo:
        return
    t0 = time.time()
    with ProcessPoolExecutor(workers, initializer=_init, initargs=(family,)) as pool:
        futs = [pool.submit(_run, (family, c)) for c in todo]
        for i, f in enumerate(as_completed(futs), 1):
            row = f.result()
            pd.DataFrame([row]).to_csv(out, mode="a", header=not out.exists(), index=False)
            print(f"  {family} {i}/{len(todo)} ({time.time() - t0:.0f}s) n={row['trades']} "
                  f"{', '.join(f'{k}={row[k]}' for k in GRID)}", flush=True)
    print(f"{family} done in {time.time() - t0:.0f}s -> {out}", flush=True)


def select() -> dict:
    """Pre-registered selection rule (reports/g2_preregistration.md, section 5)."""
    order = {_key(c): i for i, c in enumerate(combos())}
    per_family = {}
    for fam in FAMILIES:
        p = csv_path(fam)
        if not p.exists():
            raise SystemExit(f"{p} missing: run the sweep first")
        d = read_csv(fam)
        d["_order"] = [order[_key(r)] for _, r in d.iterrows()]
        if len(d) != len(combos()) or d["_order"].duplicated().any():
            raise SystemExit(f"{fam}: {len(d)} rows, expected {len(combos())} distinct settings")
        elig = d[d["trades"] >= MIN_TRADES_IS].copy()
        if elig.empty:
            per_family[fam] = None
            continue
        elig["_pf"] = elig["profit_factor"].fillna(-math.inf)
        best = elig.sort_values(["expectancy_r", "_pf", "trades", "_order"],
                                ascending=[False, False, False, True]).iloc[0]
        per_family[fam] = best.drop(labels=["_pf"]).to_dict()
    chosen = [(f, r) for f, r in per_family.items() if r is not None]
    winner = None
    if chosen:
        winner = sorted(chosen, key=lambda fr: (-fr[1]["expectancy_r"], -(fr[1]["profit_factor"] or -math.inf),
                                                -fr[1]["trades"], list(FAMILIES).index(fr[0])))[0]
    return {"per_family": per_family, "winner": winner}


def params_of(row: dict) -> dict:
    """Grid point of a CSV row, in the same types as ``combos()``."""
    p = {k: str(row[k]) for k in GRID}
    for k in ("min_trend_slope_atr", "min_rule_score", "min_sl_atr"):
        p[k] = float(p[k])
    return p


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--family", choices=[*FAMILIES, "all"], default="all")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--select", action="store_true", help="apply the selection rule to the finished CSVs")
    args = ap.parse_args()
    import fxbot

    assert Path(fxbot.__file__).resolve().is_relative_to(ROOT), f"wrong fxbot package: {fxbot.__file__}"
    if args.select:
        res = select()
        for fam, row in res["per_family"].items():
            print(f"{fam}: " + ("no setting with >= 100 trades" if row is None else
                                f"exp {row['expectancy_r']:+.3f}R PF {row['profit_factor']:.2f} n={row['trades']} "
                                f"{params_of(row)}"))
        print("WINNER: " + ("none (gate FAIL)" if res["winner"] is None else
                            f"{res['winner'][0]} {params_of(res['winner'][1])}"))
        return 0
    if not 1 <= args.workers <= 4:
        raise SystemExit("use 1 to 4 workers (the PC is short on RAM)")
    for fam in (FAMILIES if args.family == "all" else [args.family]):
        sweep(fam, args.workers)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
