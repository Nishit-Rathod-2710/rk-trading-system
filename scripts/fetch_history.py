"""Phase 4: download bar history from MT5 (read-only) and cache it for backtests.

Fetches in yearly chunks (one big copy_rates_range call fails past the terminal's max bars).
Also copies the cached ForexFactory weekly export into data/news_history/.

Run:  .venv\\Scripts\\python.exe scripts\\fetch_history.py [--start 2023-01-01]
"""

from __future__ import annotations

import argparse
import shutil
import time
from datetime import UTC, datetime

import pandas as pd

from fxbot.backtest.data import NEWS_DIR, save_bars, save_spec
from fxbot.config import PROJECT_ROOT, load_secrets, load_settings
from fxbot.mt5.gateway import MT5Error, MT5Gateway
from fxbot.mt5.market_data import MarketData


def main() -> int:
    ap = argparse.ArgumentParser()
    settings, _ = load_settings()
    ap.add_argument("--start", default=settings.backtest.start)
    ap.add_argument("--symbols", nargs="*", default=settings.symbols)
    ap.add_argument("--timeframes", nargs="*",
                    default=sorted({settings.timeframes.entry, settings.timeframes.trend}))
    args = ap.parse_args()
    start = datetime.fromisoformat(args.start).replace(tzinfo=UTC)
    now = datetime.now(UTC)

    gw = MT5Gateway(load_secrets())
    md = MarketData(gw)
    try:
        gw.connect_sync()
        for sym in args.symbols:
            spec = md.ensure_symbol_sync(sym)
            save_spec(spec)
            for tf in args.timeframes:
                parts = []
                for year in range(start.year, now.year + 1):
                    a = max(start, datetime(year, 1, 1, tzinfo=UTC))
                    b = min(now, datetime(year + 1, 1, 1, tzinfo=UTC))
                    # MT5 refuses requests while it is still downloading deep history: retry a few times.
                    for attempt in range(6):
                        try:
                            df = md.bars_range_sync(sym, tf, a, b)
                            break
                        except MT5Error:
                            if attempt == 5:
                                raise
                            time.sleep(10)
                    if len(df):
                        parts.append(df)
                full = pd.concat(parts)
                full = full[~full.index.duplicated(keep="first")].sort_index()
                # Drop the still-forming last bar.
                full = full.iloc[:-1]
                p = save_bars(full, sym, tf)
                print(f"{sym} {tf}: {len(full)} bars {full.index[0]} to {full.index[-1]} -> {p.name}")
    finally:
        gw.shutdown()

    ff = PROJECT_ROOT / "data" / "ff_calendar_thisweek.json"
    if ff.exists():
        NEWS_DIR.mkdir(parents=True, exist_ok=True)
        dest = NEWS_DIR / f"ff_{datetime.fromtimestamp(ff.stat().st_mtime, UTC):%Y-%m-%d}.json"
        shutil.copy(ff, dest)
        print(f"news: saved {dest.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
