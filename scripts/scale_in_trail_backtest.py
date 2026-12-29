"""Before / after check of the 29 Dec 2026 rules (scale-in, live trailing stop, consolidation booking) on the live
strategies, May to Dec 2026, M5 clock. Built on scripts/m5_live_combo.py, with the same limits of what is modelled: no
Jev, news blackout, add-ons or daily minimum trade. The live trailing stop is checked at each M5 close here, live every
2 seconds, so real stops react faster. Not a gate: it only shows the direction and size of the change.
Run from the project folder:  .venv\\Scripts\\python.exe -u scripts\\scale_in_trail_backtest.py
"""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor

import m5_live_combo as combo
import m5_research as m5
import numpy as np
import pandas as pd

import fxbot.backtest.engine as engine
from fxbot.trading.management import consolidation_flags

VARIANTS = {"before": (), "1 scale-in only": ("scale",), "2 live trail only": ("trail",),
            "3 consolidation only": ("flat",), "after (1 + 2 + 3)": ("scale", "trail", "flat")}


def job(name: str):
    on = VARIANTS[name]
    d = m5.data()
    s, m15 = d["s"], d["frames"]["M15"]
    tm, r = s.trade_management, s.risk
    if "scale" not in on:
        r.max_bot_positions, r.max_total_bot_lots, r.scale_in_only_in_profit = None, None, False
    if "trail" not in on:
        tm.live_trail.enabled, tm.trailing.enabled = False, True
    if "flat" not in on:
        tm.consolidation.enabled = False
    live_cfg = tm.consolidation.model_copy()

    def flags(entry, _cfg):  # flat price is judged on M15 bars, known from the close of the last one
        f = consolidation_flags(m15, live_cfg).astype(float)
        f.index = f.index + pd.Timedelta(minutes=10)  # the M5 bar that closes together with the M15 bar
        return f.reindex(entry.index, method="ffill").fillna(0.0) > 0

    tm.consolidation.bars = live_cfg.bars * 3  # the same time span in M5 bars
    engine.consolidation_flags = flags
    seen = {}
    frame = engine.trades_frame

    def capture(trades):
        seen["tf"] = frame(trades)
        return seen["tf"]

    engine.trades_frame = capture
    m5.TRAIN = (m5.TEST_START, m5.TEST_START)
    out, by_rule, blocked = combo.job((name, True, True, "live"))
    tf = seen["tf"]
    ev = sorted([(t, 1) for t in tf["entry_time"]] + [(t, -1) for t in tf["exit_time"]])
    most = int(np.max(np.cumsum([x for _, x in ev])))
    win, loss = tf.loc[tf["pnl"] > 0, "pnl"].mean(), tf.loc[tf["pnl"] < 0, "pnl"].mean()
    return {**out, "avg_win": win, "avg_loss": loss, "most_open": most}, tf["exit_reason"].value_counts().to_dict(), \
        blocked[:3]


def main() -> int:
    with ProcessPoolExecutor(len(VARIANTS)) as pool:
        res = list(pool.map(job, VARIANTS))
    cols = ["set", "test_trades", "test_per_day", "test_win", "test_pf", "test_exp_r", "test_net", "test_dd_usd",
            "last3_pf", "last3_net", "avg_win", "avg_loss", "most_open"]
    print(pd.DataFrame([o for o, _, _ in res])[cols].round(2).to_string(index=False))
    for o, exits, blocked in res:
        print(f"{o['set']}: exits {exits}; blocked {blocked}")
    return 0


if __name__ == "__main__":
    np.seterr(all="ignore")
    raise SystemExit(main())
