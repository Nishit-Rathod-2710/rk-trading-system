"""Five custom gold strategies on H1 (2010 to 2026), each with its own pre-registered, stricter go / no-go gate
(reports/s4_preregistration.md).

  D  asia   Asian-range breakout          E  ny    New York range breakout
  F  pday   prior-day high / low breakout G  nr    narrow-range (NR4 / NR7) breakout
  H  fade   false-break fade of the prior-day high / low

Steps (each strategy separately, or all):
  --sweep D..H|all      in-sample sweep, reports/s4_<strategy>_insample.csv (resumable)
  --select D..H|all     apply the selection rule
  --validate D..H|all   the ONE selected setting out-of-sample and on the hold-out, once each, plus buy and hold;
                        reports/s4_<strategy>_{oos,holdout}.html and reports/s4_gate.json

Fixed settings are the s3 ones (``s3_research.configure``: G2 costs, risk, news and sessions, lot cap 0.05 per
1,000 USD, minimum reward:risk 0.25), with entry H1 and trend H4.

Run (from the project folder):
  .venv\\Scripts\\python.exe -u scripts\\s4_research.py --sweep all --workers 3
  .venv\\Scripts\\python.exe -u scripts\\s4_research.py --select all
  .venv\\Scripts\\python.exe -u scripts\\s4_research.py --validate all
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
import gold_research as g  # noqa: E402  (also puts this repo's src first on sys.path)
import pandas as pd  # noqa: E402
import s3_research as s3  # noqa: E402

FAMILY = "H1:H4"
PERIODS = {"in_sample": ("2010-01-01", "2018-01-01"), "out_of_sample": ("2018-01-01", "2022-07-01"),
           "hold_out": ("2022-07-01", "2026-11-14")}
MIN_TRADES_IS = 100

# stricter than G2 / s3 (chosen by Nishit on 17 Nov 2026 because many more ideas are being tested)
OOS_MIN_PF, OOS_MIN_TRADES, MAX_DD = 1.25, 60, 20.0
HO_MIN_PF, HO_MIN_TRADES = 1.20, 80
HALF_MIN_TRADES, HALF_MIN_SHARE = 5, 0.60

TF4 = ["none", "trend"]
STRATS = {
    "D": {"name": "Asian-range breakout (H1)", "kind": "asia", "hours": 12,
          "grid": {"trend": TF4, "vol": ["off", "on"], "sl": ["range", "mid"], "tp_r": ["1.5", "2.5"]}},
    "E": {"name": "New York range breakout", "kind": "ny", "hours": 8,
          "grid": {"trend": TF4, "vol": ["off", "on"], "sl": ["range", "mid"], "tp_r": ["1.5", "2.5"]}},
    "F": {"name": "Prior-day high / low breakout", "kind": "pday", "hours": 24,
          "grid": {"trend": TF4, "vol": ["off", "on"], "sl_atr": ["2.0", "3.0"], "tp_r": ["1.5", "2.5"]}},
    "G": {"name": "Narrow-range day breakout", "kind": "nr", "hours": 24,
          "grid": {"nr": ["4", "7"], "trend": TF4, "sl": ["range", "mid"], "tp_r": ["1.5", "2.5"]}},
    "H": {"name": "False-break fade", "kind": "fade", "hours": 12,
          "grid": {"trend": TF4, "vol": ["off", "on"], "sl_buf": ["0.5", "1.0"], "tp_r": ["1.0", "2.0"]}},
}
KEEP, EXTRA = s3.KEEP, s3.EXTRA

_DATA: dict = {}
_CAL = None


def combos(st: str) -> list[dict]:
    grid = STRATS[st]["grid"]
    return [dict(zip(grid, v, strict=True)) for v in itertools.product(*grid.values())]


def csv_path(st: str) -> Path:
    return g.REPORTS / f"s4_{st}_insample.csv"


def params(st: str, p: dict):
    from fxbot.strategy.custom_rules import CustomParams

    kind = STRATS[st]["kind"]
    sl = {"pday": "atr", "fade": "buf"}.get(kind, p.get("sl", "range"))
    return CustomParams(kind=kind, trend=p["trend"], vol=p.get("vol", "off"), sl=sl, tp_r=float(p["tp_r"]),
                        sl_atr=float(p.get("sl_atr", 2.0)), sl_buf=float(p.get("sl_buf", 0.5)),
                        nr=int(p.get("nr", 4)))


def configure(st: str, p: dict):
    s = s3.configure("C", FAMILY, {})  # shared fixed settings; C only sets the max hold, replaced below
    s.trade_management.max_trade_duration_hours = STRATS[st]["hours"]
    return s


def rule_set(st: str, p: dict):
    from fxbot.strategy import custom_rules as cr

    prm = params(st, p)
    return functools.partial(cr.custom_evaluate, params=prm), (lambda e, u, d: cr.custom_prefilter(e, u, d, prm))


def load_data(strategy_cfg):
    from fxbot.backtest.data import load_bars, load_spec
    from fxbot.backtest.engine import SymbolData
    from fxbot.indicators import add_indicators
    from fxbot.strategy.custom_rules import custom_columns

    cols = ["open", "high", "low", "close", "tick_volume", "spread"]
    entry = add_indicators(load_bars(g.SYMBOL, "H1")[cols], strategy_cfg)
    entry = custom_columns(entry, load_bars(g.SYMBOL, "D1")[cols])
    return {g.SYMBOL: SymbolData(load_spec(g.SYMBOL), entry,
                                 add_indicators(load_bars(g.SYMBOL, "H4")[cols], strategy_cfg))}


def run_one(st: str, s, p: dict, data, cal, start: str, end: str):
    from fxbot.backtest.engine import Backtester, trades_frame
    from fxbot.backtest.metrics import summarize

    ev, pre = rule_set(st, p)
    bt = Backtester(s, data, cal, s3.SRC, None, pd.Timestamp(start, tz="UTC"), pd.Timestamp(end, tz="UTC"),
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


def _init(st: str):
    global _DATA, _CAL
    g.low_priority()
    s = configure(st, combos(st)[0])
    _DATA = load_data(s.strategy)
    _CAL = g.calendar(s.news)[0]


def _run(job):
    st, p = job
    a, b = PERIODS["in_sample"]
    t0 = time.time()
    _, _, m = run_one(st, configure(st, p), p, _DATA, _CAL, a, b)
    return {"strategy": st} | p | {k: m.get(k) for k in (*KEEP, *EXTRA)} | {"seconds": round(time.time() - t0)}


def _key(st: str, c) -> str:
    return "|".join(str(c[k]) for k in STRATS[st]["grid"])


def read_csv(st: str) -> pd.DataFrame:
    return pd.read_csv(csv_path(st), dtype={k: str for k in STRATS[st]["grid"]})


def sweep(st: str, workers: int) -> None:
    out = csv_path(st)
    done = {_key(st, r) for _, r in read_csv(st).iterrows()} if out.exists() else set()
    todo = [c for c in combos(st) if _key(st, c) not in done]
    print(f"{st} {STRATS[st]['name']}: {len(combos(st))} settings, {len(todo)} to run", flush=True)
    if not todo:
        return
    t0 = time.time()
    with ProcessPoolExecutor(workers, initializer=_init, initargs=(st,)) as pool:
        futs = [pool.submit(_run, (st, c)) for c in todo]
        for i, f in enumerate(as_completed(futs), 1):
            row = f.result()
            pd.DataFrame([row]).to_csv(out, mode="a", header=not out.exists(), index=False)
            print(f"  {st} {i}/{len(todo)} ({time.time() - t0:.0f}s) n={row['trades']} exp={row['expectancy_r']} "
                  f"{_key(st, row)}", flush=True)


def select(st: str):
    """Pre-registered selection rule (reports/s4_preregistration.md, section 5)."""
    if not csv_path(st).exists():
        raise SystemExit(f"{csv_path(st)} missing: run the sweep first")
    order = {_key(st, c): i for i, c in enumerate(combos(st))}
    d = read_csv(st)
    d["_order"] = [order[_key(st, r)] for _, r in d.iterrows()]
    if len(d) != len(combos(st)) or d["_order"].duplicated().any():
        raise SystemExit(f"{st}: {len(d)} rows, expected {len(combos(st))} distinct settings")
    elig = d[(d["trades"] >= MIN_TRADES_IS) & (d["expectancy_r"] > 0)].copy()
    if elig.empty:
        return None
    elig["_pf"] = elig["profit_factor"].fillna(-math.inf)
    return elig.sort_values(["expectancy_r", "_pf", "trades", "_order"],
                            ascending=[False, False, False, True]).iloc[0].drop(labels=["_pf"]).to_dict()


def _checks(items):
    return all(ok for ok, _ in items), [("PASS " if ok else "FAIL ") + t for ok, t in items]


def oos_pass(m):
    pf, exp, dd, n = m.get("profit_factor") or 0.0, m.get("expectancy_r") or 0.0, \
        m.get("max_drawdown_pct", math.inf), m["trades"]
    return _checks([(pf >= OOS_MIN_PF, f"profit factor {pf:.3f} >= {OOS_MIN_PF}"),
                    (exp > 0, f"expectancy {exp:+.4f}R > 0"), (dd < MAX_DD, f"max drawdown {dd:.2f}% < {MAX_DD}%"),
                    (n >= OOS_MIN_TRADES, f"trades {n} >= {OOS_MIN_TRADES}")])


def ho_pass(m):
    pf, dd, n = m.get("profit_factor") or 0.0, m.get("max_drawdown_pct", math.inf), m["trades"]
    return _checks([(pf >= HO_MIN_PF, f"profit factor {pf:.3f} >= {HO_MIN_PF}"),
                    (dd < MAX_DD, f"max drawdown {dd:.2f}% < {MAX_DD}%"),
                    (n >= HO_MIN_TRADES, f"trades {n} >= {HO_MIN_TRADES}")])


def half_years(tf: pd.DataFrame) -> pd.DataFrame:
    if not len(tf):
        return pd.DataFrame(columns=["trades", "expectancy_r"])
    t = pd.to_datetime(tf["exit_time"])
    key = t.dt.year.astype(str) + "H" + ((t.dt.month > 6).astype(int) + 1).astype(str)
    return tf.groupby(key.to_numpy())["r"].agg(trades="size", expectancy_r="mean")


def consistency_pass(halves: pd.DataFrame):
    h = halves[halves["trades"] >= HALF_MIN_TRADES]
    share = float((h["expectancy_r"] > 0).mean()) if len(h) else 0.0
    return _checks([(share >= HALF_MIN_SHARE, f"positive half-years {int((h['expectancy_r'] > 0).sum())} of "
                                              f"{len(h)} = {share:.0%} >= {HALF_MIN_SHARE:.0%}")])


def validate(st: str, write_report) -> dict:
    row = select(st)
    if row is None:
        print(f"{st}: no setting with >= {MIN_TRADES_IS} in-sample trades and expectancy > 0. GATE: FAIL\n")
        return {"strategy": STRATS[st]["name"], "winner": None, "gate": "FAIL"}
    p = {k: str(row[k]) for k in STRATS[st]["grid"]}
    print(f"{st} selected: {p} (in-sample exp {row['expectancy_r']:+.4f}R, PF {row['profit_factor']:.3f}, "
          f"n={row['trades']})")
    s = configure(st, p)
    data = load_data(s.strategy)
    cal, _ = g.calendar(s.news)
    out = {"strategy": STRATS[st]["name"], "family": FAMILY, "params": p,
           "in_sample": {k: row.get(k) for k in (*KEEP, *EXTRA)}}
    frames = []
    for label, key, judge in (("Out-of-sample", "out_of_sample", oos_pass), ("Hold-out", "hold_out", ho_pass)):
        a, b = PERIODS[key]
        r, tf, m = run_one(st, s, p, data, cal, a, b)
        frames.append(tf)
        ok, lines = judge(m)
        bh = s3.buy_and_hold(data, a, b)
        name = f"s4_{st}_{'oos' if key == 'out_of_sample' else 'holdout'}"
        title = f"Gold {STRATS[st]['name']} {label.lower()}: H1/H4 ({'PASS' if ok else 'FAIL'})"
        summary = {"research": f"Strategy {st} ({STRATS[st]['name']}), pre-registered in reports/"
                               "s4_preregistration.md", "run": f"{label}: {a} to {b} (server time)",
                   "timeframes": "entry H1, trend H4", "selected setting": ", ".join(f"{k}={v}" for k, v in p.items()),
                   "buy and hold": f"{bh['return_pct']:+.1f}%, max drawdown {bh['max_drawdown_pct']:.1f}%"}
        write_report(r, g.REPORTS / f"{name}.html", title, summary, 0.5, split_names=("First half", "Second half"))
        print(f"  {label} {a} to {b}: n={m['trades']} PF={m.get('profit_factor')} exp={m.get('expectancy_r')} "
              f"maxDD={m.get('max_drawdown_pct')} ret={m.get('return_pct')} | buy&hold {bh['return_pct']:+.1f}%")
        for line in lines:
            print("    " + line)
        out[key] = {"period": [a, b], "pass": ok, "checks": lines, "buy_and_hold": bh,
                    "metrics": {k: m.get(k) for k in (*KEEP, *EXTRA, "net_profit")},
                    "top_rejects": dict(r.rejects.most_common(12))}
    halves = half_years(pd.concat([f for f in frames if len(f)]) if any(len(f) for f in frames) else frames[0])
    ok, lines = consistency_pass(halves)
    for line in lines:
        print("    " + line)
    out["consistency"] = {"pass": ok, "checks": lines,
                          "half_years": {k: [int(v.trades), float(v.expectancy_r)] for k, v in halves.iterrows()}}
    out["gate"] = "PASS" if out["out_of_sample"]["pass"] and out["hold_out"]["pass"] and ok else "FAIL"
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
            sweep(st, args.workers)
    elif args.select:
        for st in sts:
            row = select(st)
            print(f"{st}: " + ("no eligible setting (gate FAIL)" if row is None else
                               f"exp {row['expectancy_r']:+.3f}R PF {row['profit_factor']:.2f} n={row['trades']} "
                               f"{ {k: str(row[k]) for k in STRATS[st]['grid']} }"))
    else:
        from fxbot.backtest.report import write_report

        gate_file = g.REPORTS / "s4_gate.json"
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
