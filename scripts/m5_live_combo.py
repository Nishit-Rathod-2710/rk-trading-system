"""The EMA 21 / SMA 50 M5 crossover next to today's live rules (24 Dec 2026), under the live limits: does it help?

All rules run on one M5 clock: M15 and H1 signals are placed on the M5 bar that closes at the same time, stops and
targets are checked on M5 bars, and each trade's stop is managed on its own rule's bars and time limit, as live. Not
modelled: Jev, news blackout, add-ons and the daily minimum trade. Data and costs as in scripts/m5_research.py.
Run from the project folder:  .venv\\Scripts\\python.exe -u scripts\\m5_live_combo.py
"""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace

import m5_research as m5
import numpy as np
import pandas as pd

import fxbot.backtest.engine as engine
from fxbot.backtest.data import load_bars
from fxbot.indicators import add_indicators
from fxbot.mt5.market_data import TF_MINUTES
from fxbot.strategy import setups as su
from fxbot.strategy.signal import CandidateSignal, RuleResult
from fxbot.trading.management import Decision, on_bar_close

NEW = m5.Rule("cross", "none", "retest", (("pair", "21/50"), ("sl_atr", 3.0)))


def tline_h1():
    """The live H1 trendline setup with the H4 trend: (frame, side, stop, leg)."""
    d = m5.data()
    st = d["s"].strategy
    e = d["frames"]["H1"]
    t = add_indicators(load_bars("XAUUSD", "H4", m5.HISTORY)[m5.COLS], st)
    m = su.setup_masks(e, su.setup_params("tline", st.setups["tline"]))
    k = t.index.searchsorted(e.index + pd.Timedelta(hours=1) - pd.Timedelta(hours=4), side="right") - 1
    up = ((t["close"] > t["ema_trend"]) & (t["ema_fast"] > t["ema_slow"])).to_numpy()[np.maximum(k, 0)] & (k >= 0)
    dn = ((t["close"] < t["ema_trend"]) & (t["ema_fast"] < t["ema_slow"])).to_numpy()[np.maximum(k, 0)] & (k >= 0)
    return e, np.where(m.long & up, 1, np.where(m.short & dn, -1, 0)), m.sl, m.src


def job(args):
    name, with_live, with_new, limits = args
    d = m5.data()
    e = d["frames"]["M5"]
    end = e.index[-1] + pd.Timedelta(minutes=5)
    sigs: dict = {}  # M5 bar -> [(rule, TF, side, entry, stop, atr, leg)], in the live order

    def add(label, tf, frame, side, sl, leg):
        shift = pd.Timedelta(minutes=TF_MINUTES[tf] - 5)
        c, a = frame["close"].to_numpy(float), frame["atr"].to_numpy(float)
        for i in np.flatnonzero(side):
            sigs.setdefault(frame.index[i] + shift, []).append((label, tf, int(side[i]), c[i], float(sl[i]), a[i],
                                                                f"{label}:{leg[i]}:{side[i]}"))
    if with_live:
        for r, label in zip(m5.LIVE_M15, ("london", "crossover", "smc"), strict=True):
            add(label, "M15", d["frames"]["M15"], *m5.signals(r, "M15"))
        fr, side, sl, leg = tline_h1()
        add("tline", "H1", fr, side, sl, leg)
    if with_new:
        add("crossover_m5", "M5", e, *m5.signals(NEW))
    fire = e.index.isin(list(sigs))
    taken: dict = {}  # signal bar -> (rule, TF)
    used: set = set()

    def ev(symbol, trend_df, entry_df, cfg, entry_tf):
        t = entry_df.index[-1]
        for label, tf, sg, entry, stop, atr, leg in sigs[t]:
            if leg in used:
                continue
            used.add(leg)
            taken[t] = (label, tf)
            return RuleResult(CandidateSignal(symbol, entry_tf, "buy" if sg > 0 else "sell", t, entry, stop,
                                              entry + 1.5 * (entry - stop), atr, 1.0, context={"leg_id": leg}))
        return RuleResult(None, "same leg already decided")

    hours = {"M5": 12, "M15": 12, "H1": 48}
    five = pd.Timedelta(minutes=5)
    base = d["s"].trade_management
    cfgs = {tf: base.model_copy(update={"max_trade_duration_hours": h, "exit_on_supertrend_flip": False})
            for tf, h in hours.items()}

    def manage(p, bar, now, cfg, be_buffer=0.0):  # each trade on its own rule's bars
        tf = taken[pd.Timestamp(p.open_time) - five][1] if pd.Timestamp(p.open_time) - five in taken else "M5"
        if tf != "M5":
            step = pd.Timedelta(minutes=TF_MINUTES[tf])
            at = pd.Timestamp(now)
            if at.floor(step) != at or at - step not in d["frames"][tf].index:
                return Decision()
            bar = replace(bar, atr=float(d["frames"][tf].at[at - step, "atr"]))
        return on_bar_close(p, bar, now, cfgs[tf], be_buffer=be_buffer)

    engine.on_bar_close = manage
    s = m5.settings_for("M5", limits)
    s.risk.min_reward_risk = d["s"].risk.min_reward_risk
    bt = engine.Backtester(s, {"XAUUSD": engine.SymbolData(d["spec"], e, d["frames"]["H1"])}, None, "none", None,
                           m5.TRAIN[0], end, enforce_kill_switch=False, evaluator=ev, prefilter=lambda *_: fire)
    res = bt.run()
    tf = engine.trades_frame(res.trades)
    tf["rule"] = [taken.get(t - five, ("after a gap", ""))[0] for t in tf["entry_time"]]
    out = {"set": name, "limits": limits}
    for n, a, b in (("train", *m5.TRAIN), ("test", m5.TEST_START, end), ("last3", m5.LAST3_START, end)):
        out.update({f"{n}_{k}": v for k, v in m5.stats(tf, a, b).items()})
    test = tf[tf["entry_time"] >= m5.TEST_START]
    g = test.groupby("rule")
    return out, pd.DataFrame({"trades": g.size(), "net": g["pnl"].sum(), "exp_r": g["r"].mean()}), \
        res.rejects.most_common(6)


def main() -> int:
    jobs = [("live rules", True, False, "live"), ("live rules + M5 crossover", True, True, "live"),
            ("M5 crossover alone", False, True, "live"), ("live rules + M5 crossover", True, True, "nostops")]
    with ProcessPoolExecutor(len(jobs)) as pool:
        out = list(pool.map(job, jobs))
    m5.show(pd.DataFrame([o[0] for o in out]),
            ("set", "limits", "train_per_day", "train_pf", "train_net", "test_per_day", "test_win", "test_pf",
             "test_exp_r", "test_net", "test_dd_usd", "last3_pf", "last3_net"))
    for o in out[:2]:
        print(f"\n{o[0]['set']}, test period by rule:\n{o[1].round(3).to_string()}\nblocked: {o[2]}")
    return 0


if __name__ == "__main__":
    np.seterr(all="ignore")
    raise SystemExit(main())
