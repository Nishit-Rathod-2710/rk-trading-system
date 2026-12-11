"""Four new gold strategies on H1 (2010 to 2026) on the real 5,000 USD settings, each with its own pre-registered
go / no-go gate (reports/s5_preregistration.md, 18 Nov 2026).

  I  regime   trend vs range switch (ADX: trend pullback to EMA21, or Bollinger fade)
  J  cross    EMA / SMA crossover
  K  news     momentum or fade after a high-impact USD release (approximate NFP, FOMC from 2023)
  L  squeeze  Bollinger squeeze breakout

Fixed settings: the s3 / s4 costs, news blackout and sessions (``s3_research.configure``) with the LIVE risk and
trade management of config/settings.yaml on top: 5,000 USD, 5% risk per trade, 0.5 lot cap (0.1 per 1,000 USD),
open-risk cap 10%, daily loss pause 15%, book half at +1.5R and trail the rest 2.5 ATR, min reward:risk 1.5.
No Jev, no sentiment (they cannot be replayed over 2010 to 2026).

Steps (each strategy separately, or all):
  --sweep I..L|all      in-sample sweep, reports/s5_<strategy>_insample.csv (resumable)
  --select I..L|all     apply the selection rule
  --validate I..L|all   the ONE selected setting out-of-sample and on the hold-out, once each, plus buy and hold;
                        reports/s5_<strategy>_{oos,holdout}.html and reports/s5_gate.json

Run (from the project folder):
  .venv\\Scripts\\python.exe -u scripts\\s5_research.py --sweep all --workers 3
  .venv\\Scripts\\python.exe -u scripts\\s5_research.py --select all
  .venv\\Scripts\\python.exe -u scripts\\s5_research.py --validate all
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
import s4_research as s4  # noqa: E402

FAMILY = "H1:H4"
PERIODS = s4.PERIODS  # in-sample 2010-2018, out-of-sample 2018 to 2022-07, hold-out 2022-07 to 2026-11-14

# Gate (reports/s5_preregistration.md, section 6). Profit factor, expectancy, trade counts and consistency are the
# s4 ones; drawdown is measured on the live 5% risk settings against the bot's own 30% kill switch.
OOS_MIN_PF, HO_MIN_PF, MAX_DD = 1.25, 1.20, 30.0
HALF_MIN_TRADES, HALF_MIN_SHARE = 5, 0.60
MIN_TRADES = {"IS": 100, "OOS": 60, "HO": 80}
MIN_TRADES_NEWS = {"IS": 60, "OOS": 30, "HO": 40}  # K: about 12 releases a year before 2023

TF = ["none", "trend"]
SL, TP = ["2.0", "3.0"], ["1.5", "2.5"]
STRATS = {
    "I": {"name": "Trend vs range switch", "kind": "regime", "hours": 24,
          "grid": {"adx_min": ["20", "25"], "bb_k": ["2.0", "2.5"], "sl_atr": SL, "tp_r": TP}},
    "J": {"name": "EMA / SMA crossover", "kind": "cross", "hours": 48,
          "grid": {"pair": ["9/21", "21/50"], "trend": TF, "sl_atr": SL, "tp_r": TP}},
    "K": {"name": "News momentum / fade", "kind": "news", "hours": 24,
          "grid": {"mode": ["momentum", "fade"], "min_move": ["0.5", "1.0"], "sl_atr": SL, "tp_r": TP}},
    "L": {"name": "Bollinger squeeze breakout", "kind": "squeeze", "hours": 24,
          "grid": {"n": ["50", "100"], "trend": TF, "sl_atr": SL, "tp_r": TP}},
}
KEEP, EXTRA = s3.KEEP, s3.EXTRA

_DATA: dict = {}
_CAL = None


def mins(st: str) -> dict:
    return MIN_TRADES_NEWS if st == "K" else MIN_TRADES


def combos(st: str) -> list[dict]:
    grid = STRATS[st]["grid"]
    return [dict(zip(grid, v, strict=True)) for v in itertools.product(*grid.values())]


def csv_path(st: str) -> Path:
    return g.REPORTS / f"s5_{st}_insample.csv"


def params(st: str, p: dict):
    from fxbot.strategy.s5_rules import S5Params

    # Only J and L have a trend setting; I's trend leg always uses the trend TF; K has no trend filter (section 1).
    return S5Params(kind=STRATS[st]["kind"], trend=p.get("trend", "none"), sl_atr=float(p["sl_atr"]),
                    tp_r=float(p["tp_r"]), adx_min=float(p.get("adx_min", 20)), bb_k=float(p.get("bb_k", 2.0)),
                    pair=p.get("pair", "9/21"), mode=p.get("mode", "momentum"),
                    min_move=float(p.get("min_move", 1.0)), n=int(p.get("n", 50)))


def configure(st: str, p: dict):
    """s3 / s4 fixed costs, news and sessions, with the live 5,000 USD risk and trade management on top."""
    from fxbot.config import load_settings

    live, _ = load_settings()  # the real config/settings.yaml
    s = s3.configure("C", FAMILY, {})
    session = s.risk.session
    s.risk = live.risk.model_copy(deep=True)
    s.risk.session = session  # research sessions (entry hours any), as in s3 / s4
    tm = live.trade_management.model_copy(deep=True)
    tm.exit_on_supertrend_flip = False
    tm.add_ons.enabled = False  # add-ons need Jev, which cannot be replayed
    tm.max_trade_duration_hours = STRATS[st]["hours"]
    s.trade_management = tm
    s.backtest.initial_balance = live.backtest.initial_balance
    return s


def rule_set(st: str, p: dict):
    from fxbot.strategy import s5_rules as r5

    prm = params(st, p)
    return functools.partial(r5.s5_evaluate, params=prm), (lambda e, u, d: r5.s5_prefilter(e, u, d, prm))


def load_data(strategy_cfg, cal):
    from fxbot.backtest.data import load_bars, load_spec
    from fxbot.backtest.engine import SymbolData
    from fxbot.indicators import add_indicators
    from fxbot.strategy.s5_rules import s5_columns

    cols = ["open", "high", "low", "close", "tick_volume", "spread"]
    events = [e.time for e in cal.events if e.currency == "USD" and e.impact == "High"]
    entry = s5_columns(add_indicators(load_bars(g.SYMBOL, "H1")[cols], strategy_cfg), events)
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
    m["partials"] = r.decisions.get("partial close", 0)
    for side in ("buy", "sell"):
        sub = tf[tf["direction"] == side] if len(tf) else tf
        m[f"{side}_trades"] = len(sub)
        m[f"{side}_expectancy_r"] = float(sub["r"].mean()) if len(sub) else None
    return r, tf, m


def _init(st: str):
    global _DATA, _CAL
    g.low_priority()
    s = configure(st, combos(st)[0])
    _CAL = g.calendar(s.news)[0]
    _DATA = load_data(s.strategy, _CAL)


def _run(job):
    st, p = job
    a, b = PERIODS["in_sample"]
    t0 = time.time()
    _, _, m = run_one(st, configure(st, p), p, _DATA, _CAL, a, b)
    return {"strategy": st} | p | {k: m.get(k) for k in (*KEEP, *EXTRA, "partials")} | \
        {"seconds": round(time.time() - t0)}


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
    """Pre-registered selection rule (reports/s5_preregistration.md, section 5)."""
    if not csv_path(st).exists():
        raise SystemExit(f"{csv_path(st)} missing: run the sweep first")
    order = {_key(st, c): i for i, c in enumerate(combos(st))}
    d = read_csv(st)
    d["_order"] = [order[_key(st, r)] for _, r in d.iterrows()]
    if len(d) != len(combos(st)) or d["_order"].duplicated().any():
        raise SystemExit(f"{st}: {len(d)} rows, expected {len(combos(st))} distinct settings")
    elig = d[(d["trades"] >= mins(st)["IS"]) & (d["expectancy_r"] > 0)].copy()
    if elig.empty:
        return None
    elig["_pf"] = elig["profit_factor"].fillna(-math.inf)
    return elig.sort_values(["expectancy_r", "_pf", "trades", "_order"],
                            ascending=[False, False, False, True]).iloc[0].drop(labels=["_pf"]).to_dict()


def oos_pass(m, st):
    pf, exp, dd, n = m.get("profit_factor") or 0.0, m.get("expectancy_r") or 0.0, \
        m.get("max_drawdown_pct", math.inf), m["trades"]
    need = mins(st)["OOS"]
    return s4._checks([(pf >= OOS_MIN_PF, f"profit factor {pf:.3f} >= {OOS_MIN_PF}"),
                       (exp > 0, f"expectancy {exp:+.4f}R > 0"),
                       (dd < MAX_DD, f"max drawdown {dd:.2f}% < {MAX_DD}% (kill switch, 5% risk)"),
                       (n >= need, f"trades {n} >= {need}")])


def ho_pass(m, st):
    pf, dd, n = m.get("profit_factor") or 0.0, m.get("max_drawdown_pct", math.inf), m["trades"]
    need = mins(st)["HO"]
    return s4._checks([(pf >= HO_MIN_PF, f"profit factor {pf:.3f} >= {HO_MIN_PF}"),
                       (dd < MAX_DD, f"max drawdown {dd:.2f}% < {MAX_DD}% (kill switch, 5% risk)"),
                       (n >= need, f"trades {n} >= {need}")])


def consistency_pass(halves: pd.DataFrame):
    h = halves[halves["trades"] >= HALF_MIN_TRADES]
    share = float((h["expectancy_r"] > 0).mean()) if len(h) else 0.0
    return s4._checks([(share >= HALF_MIN_SHARE, f"positive half-years {int((h['expectancy_r'] > 0).sum())} of "
                                                 f"{len(h)} = {share:.0%} >= {HALF_MIN_SHARE:.0%}")])


def validate(st: str, write_report) -> dict:
    row = select(st)
    if row is None:
        print(f"{st}: no setting with >= {mins(st)['IS']} in-sample trades and expectancy > 0. GATE: FAIL\n")
        return {"strategy": STRATS[st]["name"], "winner": None, "gate": "FAIL"}
    p = {k: str(row[k]) for k in STRATS[st]["grid"]}
    print(f"{st} selected: {p} (in-sample exp {row['expectancy_r']:+.4f}R, PF {row['profit_factor']:.3f}, "
          f"n={row['trades']})")
    s = configure(st, p)
    cal, _ = g.calendar(s.news)
    data = load_data(s.strategy, cal)
    out = {"strategy": STRATS[st]["name"], "family": FAMILY, "params": p,
           "in_sample": {k: row.get(k) for k in (*KEEP, *EXTRA, "partials")}}
    frames = []
    for label, key, judge in (("Out-of-sample", "out_of_sample", oos_pass), ("Hold-out", "hold_out", ho_pass)):
        a, b = PERIODS[key]
        r, tf, m = run_one(st, s, p, data, cal, a, b)
        frames.append(tf)
        ok, lines = judge(m, st)
        bh = s3.buy_and_hold(data, a, b)
        name = f"s5_{st}_{'oos' if key == 'out_of_sample' else 'holdout'}"
        title = f"Gold {STRATS[st]['name']} {label.lower()}: H1/H4 ({'PASS' if ok else 'FAIL'})"
        summary = {"research": f"Strategy {st} ({STRATS[st]['name']}), pre-registered in reports/"
                               "s5_preregistration.md", "run": f"{label}: {a} to {b} (server time)",
                   "timeframes": "entry H1, trend H4",
                   "account": "5,000 USD, 5% risk, 0.5 lot cap, book half at 1.5R + 2.5 ATR trailing",
                   "selected setting": ", ".join(f"{k}={v}" for k, v in p.items()),
                   "buy and hold": f"{bh['return_pct']:+.1f}%, max drawdown {bh['max_drawdown_pct']:.1f}%"}
        write_report(r, g.REPORTS / f"{name}.html", title, summary, 0.5, split_names=("First half", "Second half"))
        print(f"  {label} {a} to {b}: n={m['trades']} PF={m.get('profit_factor')} exp={m.get('expectancy_r')} "
              f"maxDD={m.get('max_drawdown_pct')} ret={m.get('return_pct')} | buy&hold {bh['return_pct']:+.1f}%")
        for line in lines:
            print("    " + line)
        out[key] = {"period": [a, b], "pass": ok, "checks": lines, "buy_and_hold": bh,
                    "metrics": {k: m.get(k) for k in (*KEEP, *EXTRA, "partials", "net_profit")},
                    "top_rejects": dict(r.rejects.most_common(12))}
    halves = s4.half_years(pd.concat([f for f in frames if len(f)]) if any(len(f) for f in frames) else frames[0])
    ok, lines = consistency_pass(halves)
    for line in lines:
        print("    " + line)
    out["consistency"] = {"pass": ok, "checks": lines,
                          "half_years": {k: [int(v.trades), float(v.expectancy_r)] for k, v in halves.iterrows()}}
    out["gate"] = "PASS" if out["out_of_sample"]["pass"] and out["hold_out"]["pass"] and ok else "FAIL"
    print(f"  {st} GATE VERDICT: {out['gate']}\n")
    return out


def smoke(st: str) -> None:
    """Code check only, on 2009-11-01 to 2010-01-01 (outside every block), first grid point; nothing is chosen."""
    p = combos(st)[0]
    s = configure(st, p)
    cal, _ = g.calendar(s.news)
    data = load_data(s.strategy, cal)
    _, tf, m = run_one(st, s, p, data, cal, "2009-11-01", "2010-01-01")
    print(f"{st} smoke {p}: trades={m['trades']}", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    grp = ap.add_mutually_exclusive_group(required=True)
    for k in ("sweep", "select", "validate", "smoke"):
        grp.add_argument(f"--{k}", choices=[*STRATS, "all"])
    ap.add_argument("--workers", type=int, default=3)
    args = ap.parse_args()
    import fxbot

    assert Path(fxbot.__file__).resolve().is_relative_to(g.ROOT), f"wrong fxbot package: {fxbot.__file__}"
    which = args.sweep or args.select or args.validate or args.smoke
    sts = list(STRATS) if which == "all" else [which]
    if args.smoke:
        for st in sts:
            smoke(st)
    elif args.sweep:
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

        gate_file = g.REPORTS / "s5_gate.json"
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
