"""Save a real gold news spike as a test fixture for the jump detector replay (tests/test_spike_replay.py).

Pulls XAUUSD ticks around a release from the running MT5 terminal, samples the bid every 2 seconds the way the bot
does (``check_jumps`` runs every 2 s on the latest tick), and stores the M15 ATR(14) the bot would have used (last
closed M15 bar before the release). Output: tests/fixtures/<name>.csv.gz with a JSON header line.

Run (MT5 terminal open):
    .venv\\Scripts\\python.exe scripts\\fetch_spike_ticks.py --utc "2026-11-10 13:30" --name xauusd_cpi_2026-11-10
Options: --symbol (default XAUUSD), --before / --after minutes (default 30 / 30), --step seconds (default 2).
"""

from __future__ import annotations

import argparse
import gzip
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import MetaTrader5 as mt5
import pandas as pd

from fxbot.indicators.core import atr as atr_series
from fxbot.timeutil import server_to_utc, utc_to_server

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--utc", required=True, help='release time in UTC, "YYYY-MM-DD HH:MM"')
    ap.add_argument("--name", required=True)
    ap.add_argument("--symbol", default="XAUUSD")
    ap.add_argument("--before", type=int, default=30)
    ap.add_argument("--after", type=int, default=30)
    ap.add_argument("--step", type=float, default=2.0)
    args = ap.parse_args()
    event = datetime.strptime(args.utc, "%Y-%m-%d %H:%M").replace(tzinfo=UTC)
    start, end = event - timedelta(minutes=args.before), event + timedelta(minutes=args.after)
    if not mt5.initialize():
        raise SystemExit(f"MT5 initialize failed: {mt5.last_error()}")
    try:
        ticks = mt5.copy_ticks_range(args.symbol, utc_to_server(start), utc_to_server(end), mt5.COPY_TICKS_INFO)
        if ticks is None or len(ticks) == 0:
            raise SystemExit(f"no ticks: {mt5.last_error()} (the server may not keep ticks that far back)")
        bars = mt5.copy_rates_range(args.symbol, mt5.TIMEFRAME_M15, utc_to_server(event - timedelta(days=2)),
                                    utc_to_server(event))
    finally:
        mt5.shutdown()

    t = pd.DataFrame(ticks)
    t["utc"] = [server_to_utc(datetime.fromtimestamp(int(ms) / 1000, UTC)) for ms in t["time_msc"]]
    t = t[t["bid"] > 0].set_index("utc").sort_index()
    df = pd.DataFrame(bars)
    df["time"] = [server_to_utc(datetime.fromtimestamp(int(s), UTC)) for s in df["time"]]
    df = df.set_index("time")
    closed = df[df.index + timedelta(minutes=15) <= event]  # bars fully closed before the release
    atr = float(atr_series(closed, 14).iloc[-1])

    # Bid as the bot would see it every ``step`` seconds: the latest tick at or before each check.
    grid = pd.date_range(start, end, freq=pd.Timedelta(seconds=args.step))
    sampled = t["bid"].reindex(t.index.union(grid)).ffill().reindex(grid).dropna()
    out = ROOT / "tests" / "fixtures" / f"{args.name}.csv.gz"
    out.parent.mkdir(parents=True, exist_ok=True)
    meta = {"symbol": args.symbol, "event_utc": event.isoformat(), "atr_m15": round(atr, 4), "step_s": args.step,
            "ticks": len(t), "source": "MetaQuotes-Demo copy_ticks_range, bid sampled like check_jumps"}
    with gzip.open(out, "wt", encoding="utf-8", newline="\n") as f:
        f.write("# " + json.dumps(meta) + "\n")
        f.write("utc,bid\n")
        for ts, bid in sampled.items():
            f.write(f"{ts.strftime('%Y-%m-%dT%H:%M:%S')},{bid:.2f}\n")
    rng = t["bid"].rolling("60s").max() - t["bid"].rolling("60s").min()
    print(f"{len(t)} ticks, {len(sampled)} samples, M15 ATR {atr:.2f}, largest 60 s range {rng.max():.2f} "
          f"at {rng.idxmax():%H:%M:%S} UTC ({rng.max() / atr:.1f} ATR). Saved {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
