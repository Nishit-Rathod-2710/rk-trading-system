"""M5 high-frequency research (24 Dec 2026, Nishit: 10 to 20 trades a day, 0.01 lot, targets 1R to 1.5R). Rules, periods
and pass mark in reports/m5_preregistration.md. Research only: nothing here changes a live entry.

  --stage single   every rule alone on M5, account limits off -> reports/m5_single.csv
  --stage combo    the selected rules together, live limits and loss stops off -> reports/m5_combo.csv

Signals come from the same vectorised masks the live evaluators use (``signals``), so a run costs seconds instead of
minutes. The crossover's "one trade per direction per day" leg is lifted here (one per cross), else it could never trade
often. No Jev, no news blackout. History: scripts/fetch_history.py bars in data/history_m5 (M5, M15, H1, H4 and spec).
Run from the project folder:  .venv\\Scripts\\python.exe -u scripts\\m5_research.py --stage single
"""

from __future__ import annotations

import argparse
import itertools
import math
import os
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from fxbot.backtest.data import load_bars, load_spec
from fxbot.backtest.engine import Backtester, SymbolData, trades_frame
from fxbot.config import PROJECT_ROOT, load_settings
from fxbot.indicators import add_indicators
from fxbot.mt5.market_data import TF_MINUTES
from fxbot.strategy import research_rules as rr
from fxbot.strategy import retest as rt
from fxbot.strategy import s5_rules as s5
from fxbot.strategy import setups as su
from fxbot.strategy.signal import CandidateSignal, RuleResult

REPORTS = PROJECT_ROOT / "reports"
HISTORY = PROJECT_ROOT / "data" / "history_m5"
COLS = ["open", "high", "low", "close", "tick_volume", "spread"]
TRAIN = (pd.Timestamp("2025-08-01", tz="UTC"), pd.Timestamp("2026-05-01", tz="UTC"))
TEST_START = pd.Timestamp("2026-05-01", tz="UTC")
LAST3_START = pd.Timestamp("2026-09-23", tz="UTC")
OFF = 10**6


@dataclass(frozen=True)
class Rule:
    kind: str  # london | cross | smc | zone | tline | emafib | squeeze | dip | regime
    trend: str = "none"  # none | trend (H1 trend) | filters (the client EMA / MACD / RSI checks)
    entry: str = "direct"  # london / cross: direct | retest
    prm: tuple = field(default=())  # other parameters as (name, value) pairs

    @property
    def label(self) -> str:
        bits = [self.kind] + ([self.entry] if self.kind in ("london", "cross") else [])
        return " ".join(bits + [f"{k}={v}" for k, v in self.prm] + [self.trend])


def grid() -> list[Rule]:
    out = []
    tr = ("none", "trend", "filters")
    for t, e, sl in itertools.product(tr, ("direct", "retest"), ("range", "mid")):
        out.append(Rule("london", t, e, (("sl", sl),)))
    for t, e, pair, sl in itertools.product(tr, ("direct", "retest"), ("9/21", "21/50"), (1.5, 3.0)):
        out.append(Rule("cross", t, e, (("pair", pair), ("sl_atr", sl))))
    for t, zone, sl in itertools.product(tr, ("ob", "fvg"), ("zone", "swing")):
        out.append(Rule("smc", t, prm=(("zone", zone), ("mode", "any"), ("sl", sl))))
    for t in tr:
        out.append(Rule("zone", t))
        out.append(Rule("squeeze", t, prm=(("sl_atr", 2.0),)))
        for sl in ("retest", "swing"):
            out.append(Rule("tline", t, prm=(("sl", sl),)))
    for ema in ("fast", "slow"):
        out.append(Rule("emafib", "trend", prm=(("ema", ema),)))
    for sl in (2.0, 3.0):
        out.append(Rule("dip", "trend", prm=(("sl_atr", sl),)))
    out.append(Rule("regime", "none", prm=(("sl_atr", 2.0),)))
    return out


_DATA: dict = {}


def data() -> dict:
    if not _DATA:
        s, _ = load_settings()
        frames = {tf: add_indicators(load_bars("XAUUSD", tf, HISTORY)[COLS], s.strategy) for tf in ("M5", "M15", "H1")}
        for tf in ("M5", "M15"):
            frames[tf] = rr.dip_columns(rr.london_columns(s5.s5_columns(frames[tf])))
        _DATA.update(s=s, frames=frames, spec=load_spec("XAUUSD", HISTORY), sig={})
    return _DATA


def trend_index(etf: str) -> np.ndarray:
    """Per entry bar: position of the last H1 bar closed at the entry bar's close (-1 = none)."""
    d = data()
    e, t = d["frames"][etf], d["frames"]["H1"]
    cutoff = e.index + pd.Timedelta(minutes=TF_MINUTES[etf]) - pd.Timedelta(hours=1)
    return t.index.searchsorted(cutoff, side="right") - 1


def signals(r: Rule, etf: str = "M5"):
    """(direction per bar: 1 / -1 / 0, stop price, leg key) for the whole history."""
    d = data()
    key = (r, etf)
    if key in d["sig"]:
        return d["sig"][key]
    e, h1, st = d["frames"][etf], d["frames"]["H1"], d["s"].strategy
    n, prm = len(e), dict(r.prm)
    c, atr = e["close"].to_numpy(float), e["atr"].to_numpy(float)
    src = np.arange(n)
    if r.kind == "london":
        p = rr.LondonParams("none", prm["sl"], 1.5, 16)
        if r.entry == "direct":
            lg, sh = rr.london_masks(e, p)
        else:
            lg, sh, src = rt.london_retest_masks(e, p, st.retest)
        hi, lo = e["asia_hi"].to_numpy(float), e["asia_lo"].to_numpy(float)
        sl = np.where(lg, lo, hi) if prm["sl"] == "range" else (hi + lo) / 2
        leg = e["utc_day"].to_numpy()  # one a day and direction, as live
    elif r.kind in ("cross", "squeeze", "regime"):
        p = s5.S5Params(r.kind, trend="none", sl_atr=prm["sl_atr"], pair=prm.get("pair", "9/21"))
        if r.kind == "regime":
            up, down = _trend(etf)
            tl, ts, rl, rs = (np.asarray(x, dtype=bool) for x in s5.regime_legs(e, p))
            lg, sh = (up & tl) | rl, (down & ts) | rs
        elif r.entry == "retest":
            lg, sh, src = rt.crossover_retest_masks(e, p, st.retest)
        else:
            lg, sh = s5.s5_masks(e, p)
        sl = np.where(lg, c - p.sl_atr * atr, c + p.sl_atr * atr)
        leg = e["utc_day"].to_numpy()[np.clip(src, 0, None)] if prm.get("daily") else src
    elif r.kind == "dip":
        lg, sh = rr.dip_masks(e, rr.DipParams())
        sl = np.where(lg, c - prm["sl_atr"] * atr, c + prm["sl_atr"] * atr)
        leg = src
    else:
        m = su.setup_masks(e, su.SetupParams(r.kind, k=3, **prm))
        lg, sh, sl, leg = m.long, m.short, m.sl, np.where(m.src >= 0, m.src, src)
    lg, sh = np.asarray(lg, dtype=bool).copy(), np.asarray(sh, dtype=bool).copy()
    if r.trend != "none":
        up, down = _trend(etf)
        lg &= up
        sh &= down
    if r.trend == "filters":
        f, hist, rsi = st.filters.rsi, e["macd_hist"].to_numpy(float), e["rsi"].to_numpy(float)
        lg &= (hist > 0) & (rsi >= f.buy_min) & (rsi <= f.buy_max)
        sh &= (hist < 0) & (rsi >= 100 - f.buy_max) & (rsi <= 100 - f.buy_min)
    side = np.where(lg, 1, np.where(sh, -1, 0))
    with np.errstate(invalid="ignore"):
        side = np.where(((c - sl) * side > 0) & (atr > 0), side, 0)
    assert len(h1) and len(side) == n
    d["sig"][key] = (side, sl, leg)
    return d["sig"][key]


def _trend(etf: str) -> tuple[np.ndarray, np.ndarray]:
    t = data()["frames"]["H1"]
    up = ((t["close"] > t["ema_trend"]) & (t["ema_fast"] > t["ema_slow"])).to_numpy()
    down = ((t["close"] < t["ema_trend"]) & (t["ema_fast"] < t["ema_slow"])).to_numpy()
    k = trend_index(etf)
    kk = np.where(k >= 0, k, 0)
    return (k >= 0) & up[kk], (k >= 0) & down[kk]


def settings_for(etf: str, limits: str):
    """``limits``: "off" (each rule alone), "live" (the live limits, 30 trades a day as set on the dashboard),
    "nostops" (live limits without the loss stops and the cooldown: research only, they are client rules) or "free"
    (also without the entry spacing and the same-direction rule)."""
    s = data()["s"].model_copy(deep=True)
    s.timeframes.entry, s.timeframes.trend = etf, "H1"
    r = s.risk
    r.min_reward_risk = 1.0  # a 1R target; live is 1.5
    r.max_trades_per_day = 30
    if limits != "live":
        r.max_losses_in_row_per_day = r.max_losses_per_week = None
        r.loss_streak_cooldown.losses = OFF
    if limits in ("off", "free"):
        r.min_entry_spacing_atr, r.same_direction_only = 0.0, False
    if limits == "off":
        r.max_trades_per_day = r.max_open_positions = r.max_positions_per_symbol = OFF
        r.max_total_open_risk_pct = r.max_daily_loss_pct = 1e6
    return s


def run(rules: list[Rule], tp_r: float, start, end, limits: str = "off", etf: str = "M5"):
    """Backtest of the rules together (first in the list wins when several signal on one bar)."""
    d = data()
    e = d["frames"][etf]
    sigs = [signals(r, etf) for r in rules]
    fire = np.logical_or.reduce([x[0] != 0 for x in sigs])
    by_bar: dict = {}

    def ev(symbol, trend_df, entry_df, cfg, entry_tf):
        t = entry_df.index[-1]
        i = e.index.get_loc(t)
        row = e.iloc[i]
        for r, (side, sl, leg) in zip(rules, sigs, strict=True):
            sg = int(side[i])
            if not sg:
                continue
            entry, stop = float(row["close"]), float(sl[i])
            tp = entry + tp_r * (entry - stop)
            by_bar[t] = r.label
            return RuleResult(CandidateSignal(symbol, entry_tf, "buy" if sg > 0 else "sell", t, entry, stop, tp,
                                              float(row["atr"]), 1.0, context={"leg_id": f"{r.label}:{leg[i]}:{sg}"}))
        return RuleResult(None, "no signal")

    bt = Backtester(settings_for(etf, limits), {"XAUUSD": SymbolData(d["spec"], e, d["frames"]["H1"])}, None, "none",
                    None, start, end, enforce_kill_switch=False, evaluator=ev, prefilter=lambda *_: fire)
    res = bt.run()
    tf = trades_frame(res.trades)
    if len(tf):
        step = pd.Timedelta(minutes=TF_MINUTES[etf])
        tf["rule"] = [by_bar.get(t - step, "after gap") for t in tf["entry_time"]]
    return res, tf


def stats(tf: pd.DataFrame, start, end, initial: float = 5000.0, etf: str = "M5") -> dict:
    idx = data()["frames"][etf].index
    idx = idx[(idx >= start) & (idx < end)]
    days = len({t.date() for t in idx if t.weekday() < 5})
    if not len(tf):
        return {"trades": 0, "per_day": 0.0}
    tf = tf[(tf["entry_time"] >= start) & (tf["entry_time"] < end)]
    p, r = tf["pnl"], tf["r"]
    eq = initial + tf.sort_values("exit_time")["pnl"].cumsum()
    peak = np.maximum(eq.cummax(), initial)
    per_day = tf.groupby(tf["entry_time"].dt.date).size()
    loss = -p[p < 0].sum()
    return {"trades": len(tf), "per_day": len(tf) / max(days, 1), "win": float((p > 0).mean()),
            "pf": float(p[p > 0].sum() / loss) if loss else math.inf, "exp_r": float(r.mean()),
            "se_r": float(r.std() / math.sqrt(len(r))) if len(r) > 1 else math.nan, "net": float(p.sum()),
            "dd_usd": float((peak - eq).max()), "dd_pct": float(((peak - eq) / peak).max() * 100),
            "days_10plus": float((per_day >= 10).sum() / max(days, 1)),
            "sl_usd": float((tf["entry"] - tf["sl"]).abs().median()),
            "max_lots": float(tf["volume"].max())}


def _single(job) -> dict:
    r, tp = job
    end = data()["frames"]["M5"].index[-1] + pd.Timedelta(minutes=5)
    _, tf = run([r], tp, TRAIN[0], end)
    out = {"kind": r.kind, "label": r.label, "tp_r": tp, "rule": repr(r)}
    for name, a, b in (("train", *TRAIN), ("test", TEST_START, end), ("last3", LAST3_START, end)):
        out.update({f"{name}_{k}": v for k, v in stats(tf, a, b).items()})
    return out


def _workers(n: int) -> int:
    return max(1, min(n, (os.cpu_count() or 4) - 3))


def select(df: pd.DataFrame) -> pd.DataFrame:
    """Per rule and target: the setting with the highest train profit factor among those with a trade a day."""
    ok = df[df["train_per_day"] >= 1].sort_values("train_pf", ascending=False)
    return ok.groupby(["kind", "tp_r"], sort=False).head(1)


def passes(r: dict) -> bool:
    return r["train_pf"] >= 1.1 and r["test_pf"] >= 1.2 and r["last3_pf"] >= 1.0 and r["test_dd_pct"] < 20 and \
        r["test_per_day"] >= 1


def show(df: pd.DataFrame, cols) -> None:
    with pd.option_context("display.width", 250, "display.max_columns", 40, "display.max_colwidth", 60,
                           "display.max_rows", 200, "display.float_format", "{:.3f}".format):
        print(df[list(cols)].to_string(index=False))


SHOW = ("label", "tp_r", "train_per_day", "train_pf", "train_exp_r", "test_per_day", "test_win", "test_pf",
        "test_exp_r", "test_se_r", "test_net", "test_dd_usd", "last3_pf", "test_sl_usd")


def single() -> None:
    jobs = [(r, tp) for r in grid() for tp in (1.0, 1.5)]
    print(f"{len(jobs)} runs", flush=True)
    with ProcessPoolExecutor(_workers(len(jobs))) as pool:
        df = pd.DataFrame(pool.map(_single, jobs, chunksize=2))
    df["PASS"] = [passes(r) for r in df.to_dict("records")]
    df.to_csv(REPORTS / "m5_single.csv", index=False)
    print("Selected on the train period, one per rule and target:")
    show(select(df).sort_values("train_pf", ascending=False), (*SHOW, "PASS"))
    print(f"\nPassing settings in the whole grid: {int(df['PASS'].sum())} of {len(df)}")


# The live M15 rules (H1 trendline left out: about 0.2 trades a day), as the yardstick
LIVE_M15 = [Rule("london", "filters", "retest", (("sl", "range"),)),
            Rule("cross", "filters", "retest", (("pair", "9/21"), ("sl_atr", 3.0), ("daily", True))),
            Rule("smc", "filters", prm=(("zone", "ob"), ("mode", "any"), ("sl", "swing"), ("hours", (7, 17))))]


def _combo(job) -> dict:
    name, rules, tp, limits, etf = job
    end = data()["frames"]["M5"].index[-1] + pd.Timedelta(minutes=5)
    res, tf = run(rules, tp, TRAIN[0], end, limits, etf)
    out = {"set": name, "tp_r": tp, "limits": limits, "rules": "; ".join(r.label for r in rules)}
    for n, a, b in (("train", *TRAIN), ("test", TEST_START, end), ("last3", LAST3_START, end)):
        out.update({f"{n}_{k}": v for k, v in stats(tf, a, b, etf=etf).items()})
    out["blocked"] = "; ".join(f"{k} x{v}" for k, v in res.rejects.most_common(4))
    return out


def combo() -> None:
    sel = select(pd.read_csv(REPORTS / "m5_single.csv")).sort_values("train_pf", ascending=False)
    jobs = [("live rules, M15", LIVE_M15, 1.5, lim, "M15") for lim in ("live", "nostops")]
    for tp in (1.0, 1.5):
        x = sel[sel["tp_r"] == tp]
        parse = {r.label: r for r in grid()}
        sets = {"M5 passing rule only": [parse[a] for a in x[x["PASS"]]["label"]],
                "M5 best five (train)": [parse[a] for a in x["label"].head(5)],
                "M5 every rule": [parse[a] for a in x["label"]]}
        jobs += [(n, rs, tp, lim, "M5") for n, rs in sets.items() if rs for lim in ("live", "nostops", "free")]
    print(f"{len(jobs)} runs", flush=True)
    with ProcessPoolExecutor(_workers(len(jobs))) as pool:
        df = pd.DataFrame(pool.map(_combo, jobs))
    df.to_csv(REPORTS / "m5_combo.csv", index=False)
    show(df, ("set", "tp_r", "limits", "train_per_day", "train_pf", "train_net", "test_per_day", "test_days_10plus",
              "test_win", "test_pf", "test_exp_r", "test_se_r", "test_net", "test_dd_usd", "last3_pf"))
    for r in df[(df["limits"] == "live") & (df["tp_r"] == 1.5)].to_dict("records"):
        print(f"\n{r['set']}: {r['rules']}\n  blocked: {r['blocked']}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=["single", "combo"], required=True)
    args = ap.parse_args()
    REPORTS.mkdir(exist_ok=True)
    single() if args.stage == "single" else combo()
    return 0


if __name__ == "__main__":
    np.seterr(all="ignore")
    raise SystemExit(main())
