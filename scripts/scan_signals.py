"""Phase 3 check: run the rule engine and risk verification over recent demo history.

Read-only (no orders). Prints how often each rule rejects, and every signal with its reasons.
This is not a backtest: it does not simulate trade outcomes (that is Phase 4).

Run:  .venv\\Scripts\\python.exe scripts\\scan_signals.py [--bars 3000] [--show 5]
"""

from __future__ import annotations

import argparse
from collections import Counter

from fxbot.config import load_secrets, load_settings
from fxbot.indicators import add_indicators
from fxbot.mt5.gateway import MT5Gateway
from fxbot.mt5.market_data import TF_MINUTES, MarketData
from fxbot.risk.sizing import position_size
from fxbot.risk.verification import verify
from fxbot.strategy.alignment import closed_trend_bars
from fxbot.strategy.rules import evaluate


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bars", type=int, default=3000)
    ap.add_argument("--show", type=int, default=3)
    args = ap.parse_args()

    settings, _ = load_settings()
    cfg = settings.strategy
    etf, ttf = settings.timeframes.entry, settings.timeframes.trend
    gw = MT5Gateway(load_secrets())
    md = MarketData(gw)
    try:
        gw.connect_sync()
        equity = gw.account_summary_sync().equity
        for sym in settings.symbols:
            spec = md.ensure_symbol_sync(sym)
            entry = add_indicators(md.bars_sync(sym, etf, args.bars), cfg)
            trend_bars = args.bars * TF_MINUTES[etf] // TF_MINUTES[ttf] + cfg.ema.trend * 2
            trend = add_indicators(md.bars_sync(sym, ttf, trend_bars), cfg)

            rejects, signals, verified = Counter(), [], []
            start = max(cfg.fibonacci.swing_lookback, cfg.ema.trend)
            for i in range(start, len(entry)):
                e = entry.iloc[: i + 1]
                t = closed_trend_bars(trend, e.index[-1], etf, ttf)
                r = evaluate(sym, t, e, cfg, etf)
                if r.signal is None:
                    reason = r.reject_reason or "?"
                    rejects["rule score too low" if reason.startswith("rule score") else reason] += 1
                    continue
                s = r.signal
                spread = float(e["spread"].iloc[-1])
                v = verify(s, spec, settings.risk, spread)
                signals.append((s, v))
                if v.passed:
                    verified.append((s, v))
                else:
                    for f in v.failures:
                        rejects["verify: " + f.split(" ")[0] + " " + f.split(" ")[1]] += 1

            days = (entry.index[-1] - entry.index[start]).days or 1
            print(f"\n=== {sym} {etf}: {len(entry) - start} bars ({days} days) ===")
            print(f"  signals from rules: {len(signals)}, passed verification: {len(verified)} "
                  f"({len(verified) / days * 7:.1f} per week)")
            for reason, n in rejects.most_common(10):
                print(f"  reject {n:5}  {reason}")
            for s, v in verified[-args.show :]:
                size = position_size(equity, settings.risk.risk_per_trade_pct, s.risk_distance, spec)
                print(f"\n  {s.bar_time} {s.direction.upper()} entry={s.entry:.{spec.digits}f} "
                      f"sl={s.sl:.{spec.digits}f} tp={s.tp:.{spec.digits}f} R:R={s.reward_risk:.2f} "
                      f"score={s.rule_score} lots={size.lots} risk=${size.risk_amount}")
                for line in s.reasons:
                    print(f"     - {line}")
                for note in v.notes:
                    print(f"     * {note}")
    finally:
        gw.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
