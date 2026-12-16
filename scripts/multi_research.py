"""Multi-strategy research (16 Dec 2026): the four setups of strategy/setups.py plus the live London breakout and
crossover, on XAUUSD M15 entry / H1 trend, with the live risk and trade management. Pass mark and periods in
reports/multi_preregistration.md.

  --stage is     in-sample grid (2022-10-01 to 2025-07-01) -> reports/multi_insample.csv
  --stage oos    selected settings on the out-of-sample period (2025-07-01 to the end) -> reports/multi_oos.csv
  --round 2      round 2 (reports/multi2_preregistration.md): H4 trend, H1 entries, 07 to 17 UTC entry hours;
                 files reports/multi2_*.csv, and a pass also needs profit factor >= 1.0 over the last 6 months

No Jev, no news blackout (not replayable). Run from the project folder:
  .venv\\Scripts\\python.exe -u scripts\\multi_research.py --stage is
"""

from __future__ import annotations

import argparse
import functools
import itertools
import math
import os
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

from fxbot.backtest.data import load_bars, load_spec
from fxbot.backtest.engine import Backtester, SymbolData, trades_frame
from fxbot.backtest.metrics import summarize
from fxbot.config import PROJECT_ROOT, load_settings
from fxbot.indicators import add_indicators
from fxbot.strategy import filters
from fxbot.strategy import research_rules as rr
from fxbot.strategy import retest as rt
from fxbot.strategy import s5_rules as s5
from fxbot.strategy import setups as su

REPORTS = PROJECT_ROOT / "reports"
COLS = ["open", "high", "low", "close", "tick_volume", "spread"]
IS = (pd.Timestamp("2022-10-01", tz="UTC"), pd.Timestamp("2025-07-01", tz="UTC"))
OOS_START = pd.Timestamp("2025-07-01", tz="UTC")
L6_START = pd.Timestamp("2026-06-16", tz="UTC")
MIN_PER_WEEK = 0.8


def grid() -> list[tuple[su.SetupParams, bool]]:
    """(params, client filters on) for every in-sample run. With the filters on, the trend option is implied
    (the EMA check is the trend TF trend), so only trend = none is run with them."""
    out: list[tuple[su.SetupParams, bool]] = []

    def add(p: su.SetupParams, trends=("none", "trend")):
        for tr in trends:
            out.append((su.SetupParams(**{**p.__dict__, "trend": tr}), False))
        out.append((su.SetupParams(**{**p.__dict__, "trend": "none"}), True))

    for k, zone, mode, sl, tp in itertools.product((3, 5), ("fvg", "ob"), ("choch", "any"), ("zone", "swing"),
                                                   (2.0, 3.0)):
        add(su.SetupParams("smc", k=k, zone=zone, mode=mode, sl=sl, tp_r=tp))
    for k, lb, t, tol, tp in itertools.product((3, 6), (80, 150), (2, 3), (0.2, 0.4), (1.6, 2.5)):
        add(su.SetupParams("zone", k=k, lookback=lb, touches=t, tol_atr=tol, tp_r=tp))
    for k, wait, sl, tp in itertools.product((3, 5), (8, 16), ("retest", "swing"), (2.0, 3.0)):
        add(su.SetupParams("tline", k=k, max_bars=wait, sl=sl, tp_r=tp))
    for k, ema, leg, tp in itertools.product((3, 5), ("fast", "slow"), (2.0, 4.0), (1.6, 2.5)):
        add(su.SetupParams("emafib", k=k, ema=ema, min_leg_atr=leg, tp_r=tp), trends=("none",))
    return out


TF_PAIRS = (("M15", "H1"), ("M15", "H4"), ("H1", "H4"))


def grid2() -> list[tuple[su.SetupParams, bool, str, str]]:
    """Round 2: (params, filters on, entry TF, trend TF). Every base setting with each entry / trend pair, entry
    hours all day or 07 to 17 UTC, and the trend as a plain filter or through the client indicator filters."""
    bases: list[su.SetupParams] = []
    for k, zone, mode, sl, tp in itertools.product((3, 5), ("fvg", "ob"), ("choch", "any"), ("zone", "swing"),
                                                   (2.0, 3.0)):
        bases.append(su.SetupParams("smc", k=k, zone=zone, mode=mode, sl=sl, tp_r=tp))
    for k, lb, t, tol, tp in itertools.product((3, 6), (80, 150), (2, 3), (0.2, 0.4), (1.6, 2.5)):
        bases.append(su.SetupParams("zone", k=k, lookback=lb, touches=t, tol_atr=tol, tp_r=tp))
    for k, wait, sl, tp in itertools.product((3, 5), (8, 16), ("retest", "swing"), (2.0, 3.0)):
        bases.append(su.SetupParams("tline", k=k, max_bars=wait, sl=sl, tp_r=tp))
    for k, ema, leg, tp in itertools.product((3, 5), ("fast", "slow"), (2.0, 4.0), (1.6, 2.5)):
        bases.append(su.SetupParams("emafib", k=k, ema=ema, min_leg_atr=leg, tp_r=tp))
    out = []
    for b, (etf, ttf), hours, filt in itertools.product(bases, TF_PAIRS, (None, (7, 17)), (False, True)):
        out.append((su.SetupParams(**{**b.__dict__, "trend": "none" if filt else "trend", "hours": hours}), filt,
                    etf, ttf))
    return out


_DATA: dict = {}


def data():
    if not _DATA:
        s, _ = load_settings()
        frames = {tf: add_indicators(load_bars("XAUUSD", tf)[COLS], s.strategy) for tf in ("M15", "H1", "H4")}
        _DATA.update(s=s, entry=frames["M15"], trend=frames["H1"], frames=frames, spec=load_spec("XAUUSD"))
    return _DATA


def settings_for(etf: str, ttf: str):
    """The live settings with another entry / trend TF (H1 entries get a 48 h trade limit, as the H1 crossover)."""
    s = data()["s"].model_copy(deep=True)
    s.timeframes.entry, s.timeframes.trend = etf, ttf
    if etf == "H1":
        s.trade_management.max_trade_duration_hours = 48
    return s


def rule(kind: str, p: su.SetupParams | None, filt: bool, etf: str = "M15"):
    """(entry frame, evaluator, prefilter) for a setup, or for the live ``london`` / ``crossover``."""
    d = data()
    s, entry = d["s"], d["frames"][etf]
    st = s.strategy
    if kind == "london":
        lc = st.london
        prm = rr.LondonParams(lc.trend, lc.sl, lc.tp_r, lc.end_hour)
        e = rr.london_columns(entry)
        ev = functools.partial(rt.london_retest_evaluate, params=prm)
        pre = rt.london_retest_prefilter(e, prm, st.retest)
        return e, filters.with_filters(ev), lambda *_: pre
    if kind == "crossover":
        cx = st.crossover
        prm = s5.S5Params("cross", trend="trend" if cx.trend_filter else "none", sl_atr=cx.sl_atr, tp_r=cx.tp_r,
                          pair=cx.pair)
        e = s5.s5_columns(entry)
        ev = functools.partial(rt.crossover_retest_evaluate, params=prm)
        pre = rt.crossover_retest_prefilter(e, prm, st.retest)
        return e, filters.with_filters(ev), lambda *_: pre
    ev = functools.partial(su.setup_evaluate, params=p)
    return entry, (filters.with_filters(ev) if filt else ev), functools.partial(su.setup_prefilter, p=p)


def backtest(evaluator, prefilter, entry, start, end, settings=None, ttf: str = "H1"):
    d = data()
    s = settings or d["s"]
    bt = Backtester(s, {"XAUUSD": SymbolData(d["spec"], entry, d["frames"][ttf])}, None, "none", None, start, end,
                    enforce_kill_switch=False, evaluator=evaluator, prefilter=prefilter)
    r = bt.run()
    tf = trades_frame(r.trades)
    m = summarize(tf, r.equity, r.initial_balance)
    weeks = max((min(end, d["entry"].index[-1]) - start).days / 7, 1)
    m["per_week"] = len(r.trades) / weeks
    if len(tf):
        for side in ("buy", "sell"):
            x = tf[tf["direction"] == side]
            m[f"{side}_n"], m[f"{side}_r"] = len(x), float(x["r"].mean()) if len(x) else math.nan
    return m, tf


def row(kind: str, p: su.SetupParams | None, filt: bool, start, end, etf: str = "M15", ttf: str = "H1") -> dict:
    entry, ev, pre = rule(kind, p, filt, etf)
    m, _ = backtest(ev, pre, entry, start, end, settings_for(etf, ttf), ttf)
    keep = ("trades", "per_week", "win_rate", "profit_factor", "expectancy_r", "net_profit", "max_drawdown_pct",
            "buy_n", "buy_r", "sell_n", "sell_r")
    return {"kind": kind, "label": p.label() if p else kind, "filters": filt, "etf": etf, "ttf": ttf,
            "params": repr(p.__dict__) if p else "", **{k: m.get(k) for k in keep}}


def _job(args):
    kind, p, filt, start, end, *tfs = args
    return row(kind, p, filt, start, end, *tfs)


def run_many(jobs, out: Path) -> pd.DataFrame:
    rows = []
    workers = max(1, min(len(jobs), (os.cpu_count() or 2) - 2))
    with ProcessPoolExecutor(workers) as pool:
        for n, r in enumerate(pool.map(_job, jobs, chunksize=1), 1):
            rows.append(r)
            if n % 10 == 0 or n == len(jobs):
                print(f"  {n}/{len(jobs)} done", flush=True)
    df = pd.DataFrame(rows)
    df.to_csv(out, index=False)
    return df


def select(df: pd.DataFrame) -> pd.DataFrame:
    """Per strategy: the in-sample setting with the highest profit factor among those with enough trades."""
    ok = df[df["per_week"] >= MIN_PER_WEEK].copy()
    ok = ok.sort_values(["profit_factor", "expectancy_r"], ascending=False)
    return ok.groupby("kind", sort=False).head(1)


def passes(m: dict, is_pf: float) -> bool:
    return (m.get("profit_factor") or 0) >= 1.2 and (m.get("max_drawdown_pct") or 100) < 20 and \
        (m.get("per_week") or 0) >= MIN_PER_WEEK and (m.get("expectancy_r") or 0) > 0 and is_pf >= 1.1


def show(df: pd.DataFrame, cols=("kind", "label", "filters", "etf", "ttf", "trades", "per_week", "win_rate",
                                  "profit_factor", "expectancy_r", "net_profit", "max_drawdown_pct", "buy_r",
                                  "sell_r")) -> None:
    with pd.option_context("display.width", 250, "display.max_columns", 30, "display.max_colwidth", 60,
                           "display.float_format", "{:.3f}".format):
        print(df[list(cols)].to_string(index=False))


def combo(kinds: list[tuple[str, su.SetupParams | None, bool]], start, end, risk: dict | None = None):
    """Several M15 strategies in one backtest (shared limits, one pending entry per bar): each bar tries them in
    the given order and takes the first signal. ``risk``: own base risk % per kind (as ``SetupCfg.risk_pct``)."""
    d = data()
    s = d["s"]
    entry = rr.london_columns(s5.s5_columns(d["frames"]["M15"]))
    parts = [(k, *rule(k, p, f)[1:]) for k, p, f in kinds]
    pres = [pre(entry, *_trend_masks(entry)) if callable(pre) else pre for _, _, pre in parts]
    union = np.logical_or.reduce(pres)
    by_bar: dict = {}  # signal bar -> strategy (the fill is the next bar's open)

    def ev(symbol, trend_df, entry_df, cfg, entry_tf):
        last = None
        for (k, f, _), pr in zip(parts, pres, strict=True):
            i = entry.index.get_loc(entry_df.index[-1])
            if not pr[i]:
                continue
            res = f(symbol, trend_df, entry_df, cfg, entry_tf)
            if res.signal is not None:
                res.signal.context["strategy"] = k
                by_bar[entry_df.index[-1]] = k
                if risk and risk.get(k):
                    res.signal.context["size_factor"] = risk[k] / s.risk.risk_per_trade_pct
                return res
            last = res
        return last

    bt = Backtester(s, {"XAUUSD": SymbolData(d["spec"], entry, d["frames"]["H1"])}, None, "none", None, start, end,
                    enforce_kill_switch=False, evaluator=ev, prefilter=lambda *_: union)
    r = bt.run()
    tf = trades_frame(r.trades)
    if len(tf):
        tf["strategy"] = [by_bar.get(t - pd.Timedelta(minutes=15), "?") for t in tf["entry_time"]]
    return r, tf


def _trend_masks(entry: pd.DataFrame):
    t = data()["frames"]["H1"]
    up = ((t["close"] > t["ema_trend"]) & (t["ema_fast"] > t["ema_slow"])).to_numpy()
    down = ((t["close"] < t["ema_trend"]) & (t["ema_fast"] < t["ema_slow"])).to_numpy()
    close_t = entry.index + pd.Timedelta(minutes=15)
    k = t.index.searchsorted(close_t - pd.Timedelta(hours=1), side="right") - 1
    kk = np.where(k >= 0, k, 0)
    return (k >= 0) & up[kk], (k >= 0) & down[kk]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=["is", "oos"], required=True)
    ap.add_argument("--round", type=int, choices=[1, 2], default=1)
    args = ap.parse_args()
    REPORTS.mkdir(exist_ok=True)
    tag = "multi" if args.round == 1 else "multi2"
    end = data()["entry"].index[-1] + pd.Timedelta(minutes=15)
    if args.stage == "is":
        if args.round == 1:
            jobs = [(p.kind, p, f, *IS) for p, f in grid()] + [(k, None, True, *IS) for k in ("london", "crossover")]
        else:
            jobs = [(p.kind, p, f, *IS, etf, ttf) for p, f, etf, ttf in grid2()]
        print(f"round {args.round} in-sample {IS[0]:%Y-%m-%d} to {IS[1]:%Y-%m-%d}: {len(jobs)} runs", flush=True)
        df = run_many(jobs, REPORTS / f"{tag}_insample.csv")
        print("\nTop 5 per strategy (in-sample, at least 0.8 trades a week):")
        ok = df[df["per_week"] >= MIN_PER_WEEK].sort_values(["profit_factor", "expectancy_r"], ascending=False)
        show(ok.groupby("kind", sort=False).head(5))
        print("\nSelected:")
        show(select(df))
        return 0
    df = pd.read_csv(REPORTS / f"{tag}_insample.csv")
    for c, v in (("etf", "M15"), ("ttf", "H1")):
        if c not in df:
            df[c] = v
    sel = select(df)
    jobs = []
    for _, r in sel.iterrows():
        p = su.SetupParams(**eval(r["params"])) if r["params"] and isinstance(r["params"], str) else None  # noqa: S307
        jobs.append((r["kind"], p, bool(r["filters"]), OOS_START, end, r["etf"], r["ttf"]))
    print(f"out-of-sample {OOS_START:%Y-%m-%d} to {end:%Y-%m-%d}: {len(jobs)} runs", flush=True)
    oos = run_many(jobs, REPORTS / f"{tag}_oos.csv")
    oos["is_pf"] = sel["profit_factor"].to_numpy()
    if args.round == 2:
        l6 = run_many([(*j[:3], L6_START, end, *j[5:]) for j in jobs], REPORTS / f"{tag}_last6m.csv")
        oos["l6_pf"] = l6["profit_factor"].to_numpy()
        oos["PASS"] = [passes(r, r["is_pf"]) and (r["l6_pf"] or 0) >= 1.0 for r in oos.to_dict("records")]
    else:
        oos["PASS"] = [passes(r, r["is_pf"]) for r in oos.to_dict("records")]
    oos.to_csv(REPORTS / f"{tag}_oos.csv", index=False)
    show(oos, ("kind", "label", "filters", "etf", "ttf", "trades", "per_week", "win_rate", "profit_factor",
               "expectancy_r", "net_profit", "max_drawdown_pct", "buy_r", "sell_r", "is_pf",
               *(("l6_pf",) if args.round == 2 else ()), "PASS"))
    return 0


if __name__ == "__main__":
    np.seterr(all="ignore")
    raise SystemExit(main())
