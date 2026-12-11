"""Phase 2 exit check (needs the MT5 panel EA): compare our indicators with MT5's built-in values.

The FxBotPanel EA exports MT5's iMA(21, EMA), iATR(14) and iMACD(12, 26, 9) for its chart symbol (M15) to
<Common>/Files/fxbot/ind_<SYMBOL>_M15.csv. This script loads the same bars from MT5, computes our versions
(EMA, ATR with SMA smoothing like iATR, MACD with an SMA signal like iMACD) and reports the differences.
EMA and MACD start from different seeds, so only the last bars (after a long warm-up) are compared.

Run:  .venv\\Scripts\\python.exe scripts\\compare_mt5_indicators.py
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from fxbot.config import load_secrets
from fxbot.indicators.core import atr, ema, macd
from fxbot.mt5.gateway import MT5Gateway
from fxbot.mt5.market_data import MarketData


def main() -> int:
    gw = MT5Gateway(load_secrets())
    md = MarketData(gw)
    try:
        gw.connect_sync()
        common = Path(gw.call_sync("terminal_info").commondata_path) / "Files" / "fxbot"
        files = sorted(common.glob("ind_*_M15.csv"))
        if not files:
            print(f"No exports in {common}. Attach FxBotPanel to a chart (ExportIndicators = true) first.")
            return 1
        ok = True
        for f in files:
            sym = f.stem.split("_")[1]
            mt = pd.read_csv(f)
            mt["time"] = pd.to_datetime(mt["time"], unit="s", utc=True)
            mt = mt.set_index("time")
            md.ensure_symbol_sync(sym)
            bars = md.bars_sync(sym, "M15", 6000)
            ours = pd.DataFrame({
                "ema21": ema(bars["close"], 21),
                "atr14": atr(bars, 14, method="sma"),
                **macd(bars["close"], 12, 26, 9, signal_method="sma").rename(
                    columns={"macd": "macd", "macd_signal": "macd_signal"})[["macd", "macd_signal"]],
            })
            joined = mt.join(ours, rsuffix="_ours", how="inner").iloc[-300:]
            print(f"{sym}: {len(joined)} common bars compared (last 300)")
            for col in ("ema21", "atr14", "macd", "macd_signal"):
                diff = (joined[col] - joined[f"{col}_ours"]).abs()
                scale = joined["atr14"].mean()
                rel = diff.max() / scale
                status = "OK" if rel < 0.01 else "CHECK"
                ok &= status == "OK"
                print(f"  {col:12} max abs diff {diff.max():.3e}  ({rel:.4%} of avg ATR)  {status}")
        print("RESULT:", "indicators match MT5" if ok else "differences found")
        return 0 if ok else 2
    finally:
        gw.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
