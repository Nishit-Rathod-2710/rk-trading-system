"""Breakout trend-following research on gold (XAUUSD), branch ``strategy/breakout``.

Follows reports/bo_preregistration.md (written and hashed before any run): periods, fixed settings, the grid,
the selection rule and the pass criteria. Three steps:

  --family all        in-sample sweep, one CSV per family (reports/bo_insample_<family>.csv, resumable)
  --select            apply the selection rule to the finished CSVs
  --validate          run the ONE selected setting once out-of-sample and once on the hold-out; write
                      reports/bo_oos.html, reports/bo_holdout.html and reports/bo_gate.json with the verdict

Fixed risk, cost, news and session settings are the G2 ones (``gold_research.configure``), plus the client's lot
cap of 0.05 lot per 1,000 USD of equity.

Run (from the project folder):
  .venv\\Scripts\\python.exe -u scripts\\breakout_research.py --family all --workers 3
  .venv\\Scripts\\python.exe -u scripts\\breakout_research.py --select
  .venv\\Scripts\\python.exe -u scripts\\breakout_research.py --validate
"""

from __future__ import annotations

import argparse
import functools
import itertools
import json
import math
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gold_holdout as gh  # noqa: E402  (pass criteria, same as G2)
import gold_research as g  # noqa: E402  (also puts this repo's src first on sys.path)
import pandas as pd  # noqa: E402

FAMILIES = ["H1:D1", "H1:H4"]  # order is the final tie-break between families
MAX_HOURS = 240
PERIODS = {  # same blocks for both families (entry TF is H1 in both), [start, end) server time
    "in_sample": ("2010-01-01", "2018-01-01"),
    "out_of_sample": ("2018-01-01", "2022-07-01"),
    "hold_out": ("2022-07-01", "2026-11-14"),
}
GRID = {  # order matters: it is the final tie-break of the selection rule
    "channel_bars": ["20", "50"],
    "sl_atr": ["2.0", "3.0"],
    "exit": ["target", "trail", "supertrend"],
    "entry_hours": ["any", "07-17"],
}
EXITS = {  # exit style -> (TP in R, breakeven at R, trailing ATR multiple or None, exit on Supertrend flip)
    "target": (3.0, 100.0, None, False),
    "trail": (10.0, 1.0, 3.0, False),
    "supertrend": (10.0, 100.0, None, True),
}
LOT_CAP_PER_1000 = 0.05
MIN_TRADES_IS = 100
KEEP = (*g.KEEP, "avg_win_r", "avg_loss_r", "max_consecutive_losses")

_DATA: dict = {}
_CAL = None


def combos() -> list[dict]:
    keys = list(GRID)
    return [dict(zip(keys, v, strict=True)) for v in itertools.product(*GRID.values())]


def csv_path(family: str) -> Path:
    return g.REPORTS / f"bo_insample_{family.replace(':', '_')}.csv"


def configure(family: str, p: dict):
    """G2 fixed settings (risk, costs, news, session) plus this grid point."""
    s = g.configure(g.base_settings(), "H1:H4", {"entry_hours": p["entry_hours"], "min_trend_slope_atr": 0.0,
                                                  "min_rule_score": 1.0, "min_sl_atr": 1.0, "min_sl_price": "off"})
    s.timeframes.entry, s.timeframes.trend = family.split(":")
    s.risk.max_lots_per_1000_equity = LOT_CAP_PER_1000
    _, be, trail, flip = EXITS[p["exit"]]
    tm = s.trade_management
    tm.max_trade_duration_hours = MAX_HOURS
    tm.breakeven_at_r = be
    tm.trailing.enabled = trail is not None
    tm.trailing.atr_mult = trail or 1.5
    tm.exit_on_supertrend_flip = flip
    return s


def rule_set(p: dict):
    from fxbot.strategy import breakout

    params = breakout.BreakoutParams(int(p["channel_bars"]), float(p["sl_atr"]), EXITS[p["exit"]][0])
    ev = functools.partial(breakout.evaluate, params=params)

    def pre(entry, up, down):
        return breakout.prefilter(entry, up, down, params)

    return ev, pre


def load_family(family: str, strategy_cfg):
    from fxbot.backtest.data import load_bars, load_spec
    from fxbot.backtest.engine import SymbolData
    from fxbot.indicators import add_indicators

    entry_tf, trend_tf = family.split(":")
    cols = ["open", "high", "low", "close", "tick_volume", "spread"]
    return {g.SYMBOL: SymbolData(load_spec(g.SYMBOL),
                                 add_indicators(load_bars(g.SYMBOL, entry_tf)[cols], strategy_cfg),
                                 add_indicators(load_bars(g.SYMBOL, trend_tf)[cols], strategy_cfg))}


def run_one(s, p: dict, data, cal, src: str, start: str, end: str):
    from fxbot.backtest.engine import Backtester, trades_frame
    from fxbot.backtest.metrics import summarize

    ev, pre = rule_set(p)
    bt = Backtester(s, data, cal, src, None, pd.Timestamp(start, tz="UTC"), pd.Timestamp(end, tz="UTC"),
                    enforce_kill_switch=False, evaluator=ev, prefilter=pre)
    r = bt.run()
    tf = trades_frame(r.trades)
    m = summarize(tf, r.equity, r.initial_balance)
    m["kill_switch_would_fire"] = len(bt.would_halt)
    m["daily_loss_pauses"] = r.decisions.get("daily loss pause", 0)
    for side in ("buy", "sell"):
        sub = tf[tf["direction"] == side] if len(tf) else tf
        m[f"{side}_trades"] = len(sub)
        m[f"{side}_expectancy_r"] = float(sub["r"].mean()) if len(sub) else None
    return r, tf, m


SRC = "approximate USD events (NFP all years, FOMC from 2023)"


def _init(family: str):
    global _DATA, _CAL
    g.low_priority()
    s = configure(family, combos()[0])
    _DATA = load_family(family, s.strategy)  # indicator settings are the same for every grid point
    _CAL = g.calendar(s.news)[0]


def _run(job):
    family, p = job
    a, b = PERIODS["in_sample"]
    t0 = time.time()
    _, _, m = run_one(configure(family, p), p, _DATA, _CAL, SRC, a, b)
    return {"family": family} | p | {k: m.get(k) for k in KEEP} | {
        k: m.get(k) for k in ("kill_switch_would_fire", "daily_loss_pauses", "buy_trades", "buy_expectancy_r",
                              "sell_trades", "sell_expectancy_r")} | {"seconds": round(time.time() - t0)}


def _key(c) -> str:
    return "|".join(str(c[k]) for k in GRID)


def read_csv(family: str) -> pd.DataFrame:
    return pd.read_csv(csv_path(family), dtype={k: str for k in GRID})


def sweep(family: str, workers: int) -> None:
    out = csv_path(family)
    done = {_key(r) for _, r in read_csv(family).iterrows()} if out.exists() else set()
    todo = [c for c in combos() if _key(c) not in done]
    a, b = PERIODS["in_sample"]
    print(f"{family}: {len(combos())} settings, {len(todo)} to run, in-sample {a} to {b}, {workers} workers",
          flush=True)
    if not todo:
        return
    t0 = time.time()
    with ProcessPoolExecutor(workers, initializer=_init, initargs=(family,)) as pool:
        futs = [pool.submit(_run, (family, c)) for c in todo]
        for i, f in enumerate(as_completed(futs), 1):
            row = f.result()
            pd.DataFrame([row]).to_csv(out, mode="a", header=not out.exists(), index=False)
            print(f"  {family} {i}/{len(todo)} ({time.time() - t0:.0f}s) n={row['trades']} "
                  f"exp={row['expectancy_r']} {', '.join(f'{k}={row[k]}' for k in GRID)}", flush=True)
    print(f"{family} done in {time.time() - t0:.0f}s -> {out}", flush=True)


def select() -> dict:
    """Pre-registered selection rule (reports/bo_preregistration.md, section 5)."""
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
                                                -fr[1]["trades"], FAMILIES.index(fr[0])))[0]
    return {"per_family": per_family, "winner": winner}


def params_of(row: dict) -> dict:
    return {k: str(row[k]) for k in GRID}


def summary_for_report(s, family: str, p: dict, label: str, a: str, b: str) -> dict:
    tp, be, trail, flip = EXITS[p["exit"]]
    return {
        "research": "Breakout trend-following on gold, pre-registered in reports/bo_preregistration.md",
        "run": f"{label}: {a} to {b} (server time)",
        "symbol": g.SYMBOL,
        "timeframes": f"entry {s.timeframes.entry}, trend {s.timeframes.trend}",
        "selected setting": ", ".join(f"{k}={v}" for k, v in p.items()),
        "risk": f"{s.risk.risk_per_trade_pct}% per trade, up to {s.risk.max_positions_per_symbol} open, "
                f"{s.risk.max_trades_per_day} per day, open-risk cap {s.risk.max_total_open_risk_pct}%, lot cap "
                f"{LOT_CAP_PER_1000} per 1,000 equity, daily loss {s.risk.max_daily_loss_pct}%, total drawdown "
                f"{s.risk.max_total_drawdown_pct}% (research mode)",
        "spread checks": f"max {s.risk.max_spread_atr} ATR and {s.risk.max_spread_price} USD",
        "trade management": f"SL {p['sl_atr']} ATR, TP {tp}R, breakeven "
                            f"{'off' if be >= 100 else f'at {be}R'}, trailing "
                            f"{f'{trail} ATR' if trail else 'off'}, Supertrend exit {'on' if flip else 'off'}, "
                            f"max {MAX_HOURS} h",
    }


def validate() -> int:
    from fxbot.backtest.report import write_report

    sel = select()
    gate_file = g.REPORTS / "bo_gate.json"
    if sel["winner"] is None:
        print("No family has a setting with >= 100 in-sample trades: nothing to test. GATE: FAIL")
        gate_file.write_text(json.dumps({"winner": None, "gate": "FAIL"}, indent=1))
        return 0
    family, row = sel["winner"]
    p = params_of(row)
    print(f"selected: {family} {p} (in-sample exp {row['expectancy_r']:+.4f}R, PF {row['profit_factor']:.3f}, "
          f"n={row['trades']})")
    s = configure(family, p)
    data = load_family(family, s.strategy)
    cal, _ = g.calendar(s.news)
    out = {"family": family, "params": p, "in_sample": {k: row.get(k) for k in KEEP}}
    for label, key, name, judge in (("Out-of-sample", "out_of_sample", "bo_oos", gh.oos_pass),
                                    ("Hold-out", "hold_out", "bo_holdout", gh.ho_pass)):
        a, b = PERIODS[key]
        r, _, m = run_one(s, p, data, cal, SRC, a, b)
        ok, lines = judge(m)
        title = f"Gold breakout {label.lower()}: {family.replace(':', '/')} ({'PASS' if ok else 'FAIL'})"
        write_report(r, g.REPORTS / f"{name}.html", title, summary_for_report(s, family, p, label, a, b), 0.5,
                     split_names=gh.HALVES)
        print(f"\n{label} {a} to {b}: n={m['trades']} PF={m.get('profit_factor')} exp={m.get('expectancy_r')} "
              f"maxDD={m.get('max_drawdown_pct')} ret={m.get('return_pct')} swap={m.get('total_swap')}")
        for line in lines:
            print("  " + line)
        print(f"  -> {label.upper()} {'PASS' if ok else 'FAIL'}")
        out[name] = {"period": [a, b], "pass": ok, "checks": lines,
                     "metrics": {k: m.get(k) for k in (*KEEP, "kill_switch_would_fire", "daily_loss_pauses",
                                                         "net_profit", "buy_trades", "buy_expectancy_r",
                                                         "sell_trades", "sell_expectancy_r")},
                     "decisions": dict(r.decisions), "top_rejects": dict(r.rejects.most_common(12))}
    out["gate"] = "PASS" if out["bo_oos"]["pass"] and out["bo_holdout"]["pass"] else "FAIL"
    print(f"\nGATE VERDICT: {out['gate']}")
    gate_file.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--family", choices=[*FAMILIES, "all"])
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--select", action="store_true")
    ap.add_argument("--validate", action="store_true")
    args = ap.parse_args()
    import fxbot

    assert Path(fxbot.__file__).resolve().is_relative_to(g.ROOT), f"wrong fxbot package: {fxbot.__file__}"
    if args.select:
        res = select()
        for fam, row in res["per_family"].items():
            print(f"{fam}: " + ("no setting with >= 100 trades" if row is None else
                                f"exp {row['expectancy_r']:+.3f}R PF {row['profit_factor']:.2f} n={row['trades']} "
                                f"{params_of(row)}"))
        print("WINNER: " + ("none (gate FAIL)" if res["winner"] is None else
                            f"{res['winner'][0]} {params_of(res['winner'][1])}"))
        return 0
    if args.validate:
        return validate()
    if not args.family:
        ap.error("give --family, --select or --validate")
    if not 1 <= args.workers <= 4:
        raise SystemExit("use 1 to 4 workers (the PC is short on RAM)")
    for fam in (FAMILIES if args.family == "all" else [args.family]):
        sweep(fam, args.workers)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
