"""Three gold strategies, each with its own pre-registered go / no-go gate (reports/s3_preregistration.md).

  A  trend_long  buy-only trend (H4/D1, H1/D1)
  B  dip         buy the dip / sell the rally with RSI(2) (H1/D1, H4/D1)
  C  london      London breakout of the Asian range (M15/H1)

Steps (each strategy separately, or all):
  --sweep A|B|C|all      in-sample sweep, reports/s3_<strategy>_insample_<family>.csv (resumable)
  --select A|B|C|all     apply the selection rule
  --validate A|B|C|all   run the ONE selected setting out-of-sample and on the hold-out, once each, plus the
                         buy-and-hold benchmark; reports/s3_<strategy>_{oos,holdout}.html and reports/s3_gate.json

Fixed risk, cost, news and session settings are the G2 ones (``gold_research.configure``), plus the client's lot
cap (0.05 lot per 1,000 USD) and a minimum reward:risk of 0.25 (the target is set by each rule set's design).

Run (from the project folder):
  .venv\\Scripts\\python.exe -u scripts\\s3_research.py --sweep all --workers 3
  .venv\\Scripts\\python.exe -u scripts\\s3_research.py --select all
  .venv\\Scripts\\python.exe -u scripts\\s3_research.py --validate all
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

LOT_CAP_PER_1000 = 0.05
MIN_REWARD_RISK = 0.25
MIN_TRADES_IS = 100
SRC = "approximate USD events (NFP all years, FOMC from 2023)"
KEEP = (*g.KEEP, "avg_win_r", "avg_loss_r", "max_consecutive_losses")

P_H4 = {"in_sample": ("2005-07-01", "2014-01-01"), "out_of_sample": ("2014-01-01", "2020-01-01"),
        "hold_out": ("2020-01-01", "2026-11-14")}
P_H1 = {"in_sample": ("2010-01-01", "2018-01-01"), "out_of_sample": ("2018-01-01", "2022-07-01"),
        "hold_out": ("2022-07-01", "2026-11-14")}
P_M15 = {"in_sample": ("2022-09-01", "2024-07-01"), "out_of_sample": ("2024-07-01", "2025-09-01"),
         "hold_out": ("2025-09-01", "2026-11-14")}

# family order in each dict is the final tie-break between families
STRATS = {
    "A": {"name": "Buy-only trend", "families": {"H4:D1": P_H4, "H1:D1": P_H1},
          "grid": {"dip": ["fast", "slow"], "sl_atr": ["2.0", "3.0"], "exit": ["target", "trail"]}},
    "B": {"name": "Buy the dip / sell the rally (RSI 2)", "families": {"H1:D1": P_H1, "H4:D1": P_H4},
          "grid": {"rsi_level": ["5", "10"], "sl_atr": ["2.0", "3.0"], "tp_atr": ["1.0", "2.0"],
                   "hold": ["short", "long"]}},
    "C": {"name": "London breakout", "families": {"M15:H1": P_M15},
          "grid": {"trend": ["none", "trend"], "sl": ["range", "mid"], "tp_r": ["1.5", "2.5"],
                   "end_hour": ["10", "13"]}},
}
A_EXITS = {"target": (3.0, 100.0, None), "trail": (10.0, 1.0, 3.0)}  # TP R, breakeven at R, trailing ATR
A_HOURS = {"H4:D1": 720, "H1:D1": 240}
B_HOURS = {"H1:D1": {"short": 24, "long": 72}, "H4:D1": {"short": 96, "long": 240}}
C_HOURS = 12

_DATA: dict = {}
_CAL = None


def combos(st: str) -> list[dict]:
    grid = STRATS[st]["grid"]
    return [dict(zip(grid, v, strict=True)) for v in itertools.product(*grid.values())]


def csv_path(st: str, family: str) -> Path:
    return g.REPORTS / f"s3_{st}_insample_{family.replace(':', '_')}.csv"


def configure(st: str, family: str, p: dict):
    s = g.configure(g.base_settings(), "H1:H4", {"entry_hours": "any", "min_trend_slope_atr": 0.0,
                                                  "min_rule_score": 1.0, "min_sl_atr": 1.0, "min_sl_price": "off"})
    s.timeframes.entry, s.timeframes.trend = family.split(":")
    s.risk.max_lots_per_1000_equity = LOT_CAP_PER_1000
    s.risk.min_reward_risk = MIN_REWARD_RISK
    tm = s.trade_management
    tm.breakeven_at_r, tm.trailing.enabled, tm.exit_on_supertrend_flip = 100.0, False, False
    if st == "A":
        _, be, trail = A_EXITS[p["exit"]]
        tm.max_trade_duration_hours = A_HOURS[family]
        tm.breakeven_at_r = be
        tm.trailing.enabled = trail is not None
        tm.trailing.atr_mult = trail or 1.5
    elif st == "B":
        tm.max_trade_duration_hours = B_HOURS[family][p["hold"]]
    else:
        tm.max_trade_duration_hours = C_HOURS
    return s


def rule_set(st: str, p: dict):
    from fxbot.strategy import research_rules as rr

    if st == "A":
        prm = rr.TrendLongParams(p["dip"], float(p["sl_atr"]), A_EXITS[p["exit"]][0])
        ev, pre = rr.trend_long_evaluate, rr.trend_long_prefilter
    elif st == "B":
        prm = rr.DipParams(float(p["rsi_level"]), float(p["sl_atr"]), float(p["tp_atr"]))
        ev, pre = rr.dip_evaluate, rr.dip_prefilter
    else:
        prm = rr.LondonParams(p["trend"], p["sl"], float(p["tp_r"]), int(p["end_hour"]))
        ev, pre = rr.london_evaluate, rr.london_prefilter
    return functools.partial(ev, params=prm), (lambda e, u, d: pre(e, u, d, prm))


def load_family(st: str, family: str, strategy_cfg):
    from fxbot.backtest.data import load_bars, load_spec
    from fxbot.backtest.engine import SymbolData
    from fxbot.indicators import add_indicators
    from fxbot.strategy import research_rules as rr

    entry_tf, trend_tf = family.split(":")
    cols = ["open", "high", "low", "close", "tick_volume", "spread"]
    entry = add_indicators(load_bars(g.SYMBOL, entry_tf)[cols], strategy_cfg)
    if st == "B":
        entry = rr.dip_columns(entry)
    elif st == "C":
        entry = rr.london_columns(entry)
    return {g.SYMBOL: SymbolData(load_spec(g.SYMBOL), entry,
                                 add_indicators(load_bars(g.SYMBOL, trend_tf)[cols], strategy_cfg))}


def run_one(st: str, s, p: dict, data, cal, start: str, end: str):
    from fxbot.backtest.engine import Backtester, trades_frame
    from fxbot.backtest.metrics import summarize

    ev, pre = rule_set(st, p)
    bt = Backtester(s, data, cal, SRC, None, pd.Timestamp(start, tz="UTC"), pd.Timestamp(end, tz="UTC"),
                    enforce_kill_switch=False, evaluator=ev, prefilter=pre)
    r = bt.run()
    tf = trades_frame(r.trades)
    m = summarize(tf, r.equity, r.initial_balance)
    m["kill_switch_would_fire"] = len(bt.would_halt)
    m["daily_loss_pauses"] = r.decisions.get("daily loss pause", 0)
    m["lot_capped"] = r.decisions.get("opened smaller (lot cap)", 0)
    for side in ("buy", "sell"):
        sub = tf[tf["direction"] == side] if len(tf) else tf
        m[f"{side}_trades"] = len(sub)
        m[f"{side}_expectancy_r"] = float(sub["r"].mean()) if len(sub) else None
    return r, tf, m


def buy_and_hold(data, start: str, end: str) -> dict:
    c = next(iter(data.values())).entry["close"]
    c = c[(c.index >= pd.Timestamp(start, tz="UTC")) & (c.index < pd.Timestamp(end, tz="UTC"))]
    dd = float(((c.cummax() - c) / c.cummax()).max() * 100)
    return {"return_pct": float((c.iloc[-1] / c.iloc[0] - 1) * 100), "max_drawdown_pct": dd,
            "from": float(c.iloc[0]), "to": float(c.iloc[-1])}


EXTRA = ("kill_switch_would_fire", "daily_loss_pauses", "lot_capped", "buy_trades", "buy_expectancy_r",
         "sell_trades", "sell_expectancy_r")


def _init(st: str, family: str):
    global _DATA, _CAL
    g.low_priority()
    s = configure(st, family, combos(st)[0])
    _DATA = load_family(st, family, s.strategy)
    _CAL = g.calendar(s.news)[0]


def _run(job):
    st, family, p = job
    a, b = STRATS[st]["families"][family]["in_sample"]
    t0 = time.time()
    _, _, m = run_one(st, configure(st, family, p), p, _DATA, _CAL, a, b)
    return {"strategy": st, "family": family} | p | {k: m.get(k) for k in (*KEEP, *EXTRA)} | {
        "seconds": round(time.time() - t0)}


def _key(st: str, c) -> str:
    return "|".join(str(c[k]) for k in STRATS[st]["grid"])


def read_csv(st: str, family: str) -> pd.DataFrame:
    return pd.read_csv(csv_path(st, family), dtype={k: str for k in STRATS[st]["grid"]})


def sweep(st: str, family: str, workers: int) -> None:
    out = csv_path(st, family)
    done = {_key(st, r) for _, r in read_csv(st, family).iterrows()} if out.exists() else set()
    todo = [c for c in combos(st) if _key(st, c) not in done]
    a, b = STRATS[st]["families"][family]["in_sample"]
    print(f"{st} {family}: {len(combos(st))} settings, {len(todo)} to run, in-sample {a} to {b}", flush=True)
    if not todo:
        return
    t0 = time.time()
    with ProcessPoolExecutor(workers, initializer=_init, initargs=(st, family)) as pool:
        futs = [pool.submit(_run, (st, family, c)) for c in todo]
        for i, f in enumerate(as_completed(futs), 1):
            row = f.result()
            pd.DataFrame([row]).to_csv(out, mode="a", header=not out.exists(), index=False)
            print(f"  {st} {family} {i}/{len(todo)} ({time.time() - t0:.0f}s) n={row['trades']} "
                  f"exp={row['expectancy_r']} {_key(st, row)}", flush=True)
    print(f"{st} {family} done in {time.time() - t0:.0f}s -> {out}", flush=True)


def select(st: str) -> dict:
    """Pre-registered selection rule (reports/s3_preregistration.md, section 5)."""
    fams = list(STRATS[st]["families"])
    order = {_key(st, c): i for i, c in enumerate(combos(st))}
    per_family = {}
    for fam in fams:
        p = csv_path(st, fam)
        if not p.exists():
            raise SystemExit(f"{p} missing: run the sweep first")
        d = read_csv(st, fam)
        d["_order"] = [order[_key(st, r)] for _, r in d.iterrows()]
        if len(d) != len(combos(st)) or d["_order"].duplicated().any():
            raise SystemExit(f"{st} {fam}: {len(d)} rows, expected {len(combos(st))} distinct settings")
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
                                                -fr[1]["trades"], fams.index(fr[0])))[0]
    return {"per_family": per_family, "winner": winner}


def params_of(st: str, row: dict) -> dict:
    return {k: str(row[k]) for k in STRATS[st]["grid"]}


def validate(st: str, write_report) -> dict:
    sel = select(st)
    if sel["winner"] is None:
        print(f"{st}: no family has a setting with >= {MIN_TRADES_IS} in-sample trades. GATE: FAIL")
        return {"winner": None, "gate": "FAIL"}
    family, row = sel["winner"]
    p = params_of(st, row)
    print(f"{st} selected: {family} {p} (in-sample exp {row['expectancy_r']:+.4f}R, PF {row['profit_factor']:.3f},"
          f" n={row['trades']})")
    s = configure(st, family, p)
    data = load_family(st, family, s.strategy)
    cal, _ = g.calendar(s.news)
    out = {"strategy": STRATS[st]["name"], "family": family, "params": p,
           "in_sample": {k: row.get(k) for k in (*KEEP, *EXTRA)}}
    for label, key, judge in (("Out-of-sample", "out_of_sample", gh.oos_pass), ("Hold-out", "hold_out", gh.ho_pass)):
        a, b = STRATS[st]["families"][family][key]
        r, _, m = run_one(st, s, p, data, cal, a, b)
        ok, lines = judge(m)
        bh = buy_and_hold(data, a, b)
        name = f"s3_{st}_{'oos' if key == 'out_of_sample' else 'holdout'}"
        title = f"Gold {STRATS[st]['name']} {label.lower()}: {family.replace(':', '/')} ({'PASS' if ok else 'FAIL'})"
        summary = {"research": f"Strategy {st} ({STRATS[st]['name']}), pre-registered in reports/"
                               "s3_preregistration.md", "run": f"{label}: {a} to {b} (server time)",
                   "timeframes": f"entry {s.timeframes.entry}, trend {s.timeframes.trend}",
                   "selected setting": ", ".join(f"{k}={v}" for k, v in p.items()),
                   "buy and hold": f"{bh['return_pct']:+.1f}%, max drawdown {bh['max_drawdown_pct']:.1f}%"}
        write_report(r, g.REPORTS / f"{name}.html", title, summary, 0.5, split_names=gh.HALVES)
        print(f"  {label} {a} to {b}: n={m['trades']} PF={m.get('profit_factor')} exp={m.get('expectancy_r')} "
              f"maxDD={m.get('max_drawdown_pct')} ret={m.get('return_pct')} | buy&hold {bh['return_pct']:+.1f}% "
              f"DD {bh['max_drawdown_pct']:.1f}%")
        for line in lines:
            print("    " + line)
        print(f"    -> {label.upper()} {'PASS' if ok else 'FAIL'}")
        out[key] = {"period": [a, b], "pass": ok, "checks": lines, "buy_and_hold": bh,
                    "metrics": {k: m.get(k) for k in (*KEEP, *EXTRA, "net_profit")},
                    "decisions": dict(r.decisions), "top_rejects": dict(r.rejects.most_common(12))}
    out["gate"] = "PASS" if out["out_of_sample"]["pass"] and out["hold_out"]["pass"] else "FAIL"
    print(f"  {st} GATE VERDICT: {out['gate']}\n")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    grp = ap.add_mutually_exclusive_group(required=True)
    for k in ("sweep", "select", "validate"):
        grp.add_argument(f"--{k}", choices=[*STRATS, "all"])
    ap.add_argument("--workers", type=int, default=3)
    args = ap.parse_args()
    import fxbot

    assert Path(fxbot.__file__).resolve().is_relative_to(g.ROOT), f"wrong fxbot package: {fxbot.__file__}"
    which = args.sweep or args.select or args.validate
    sts = list(STRATS) if which == "all" else [which]
    if args.sweep:
        if not 1 <= args.workers <= 4:
            raise SystemExit("use 1 to 4 workers (the PC is short on RAM)")
        for st in sts:
            for fam in STRATS[st]["families"]:
                sweep(st, fam, args.workers)
    elif args.select:
        for st in sts:
            res = select(st)
            for fam, row in res["per_family"].items():
                print(f"{st} {fam}: " + ("no setting with >= 100 trades" if row is None else
                                         f"exp {row['expectancy_r']:+.3f}R PF {row['profit_factor']:.2f} "
                                         f"n={row['trades']} {params_of(st, row)}"))
            print(f"{st} WINNER: " + ("none (gate FAIL)" if res["winner"] is None else
                                      f"{res['winner'][0]} {params_of(st, res['winner'][1])}"))
    else:
        from fxbot.backtest.report import write_report

        gate_file = g.REPORTS / "s3_gate.json"
        allres = json.loads(gate_file.read_text(encoding="utf-8")) if gate_file.exists() else {}
        for st in sts:
            if st in allres:
                print(f"{st}: already validated (each setting runs once on the test blocks); see {gate_file}")
                continue
            allres[st] = validate(st, write_report)
            gate_file.write_text(json.dumps(allres, indent=1, default=str), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
