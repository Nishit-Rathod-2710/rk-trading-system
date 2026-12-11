"""Phase G0: XAUUSD spread profile by UTC hour from MT5 tick history (read-only).

For the last N days of ticks (fetched in daily chunks) it prints, per UTC hour and overall:
- spread (ask - bid) median / p90 / p99 in USD and in points, sampled once per minute
  (last tick of each minute, so busy minutes do not dominate) and the per-minute maximum p99,
- the M15 ATR(14) median (simple average of true range, as MT5 iATR),
- spread / ATR ratio median and p90 / p99 (ATR of the last closed M15 bar at that minute).
It also shows the spread just before and after the daily break, and how often candidate
max_spread_atr / max_spread_price limits would block a minute.

Run:  .venv\\Scripts\\python.exe scripts\\spread_profile.py [--symbol XAUUSD] [--days 14]
"""

from __future__ import annotations

import argparse
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import MetaTrader5 as mt5
import numpy as np
import pandas as pd
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
SERVER_SHIFT = pd.Timedelta(hours=7)  # MetaQuotes-Demo server time = New York + 7h


def connect() -> None:
    load_dotenv(ROOT / ".env")
    kw: dict = {"timeout": 60_000}
    path = os.getenv("MT5_TERMINAL_PATH") or r"C:\Program Files\MetaTrader 5\terminal64.exe"
    if os.getenv("MT5_LOGIN"):
        kw["login"] = int(os.environ["MT5_LOGIN"])
        if os.getenv("MT5_PASSWORD"):
            kw["password"] = os.environ["MT5_PASSWORD"]
        if os.getenv("MT5_SERVER"):
            kw["server"] = os.environ["MT5_SERVER"]
    if not mt5.initialize(path, **kw):
        raise SystemExit(f"MT5 initialize failed: {mt5.last_error()}")


def server_index_to_utc(idx: pd.DatetimeIndex) -> pd.DatetimeIndex:
    naive = idx.tz_localize(None) - SERVER_SHIFT
    return naive.tz_localize("America/New_York", ambiguous="NaT", nonexistent="shift_forward").tz_convert(UTC)


def fetch_ticks(sym: str, start: datetime, end: datetime) -> pd.DataFrame:
    parts = []
    day = start
    while day < end:
        nxt = min(day + timedelta(days=1), end)
        t = mt5.copy_ticks_range(sym, day, nxt, mt5.COPY_TICKS_INFO)
        if t is not None and len(t):
            parts.append(pd.DataFrame(t)[["time_msc", "bid", "ask"]])
        elif t is None:
            print(f"  ticks {day:%Y-%m-%d}: None ({mt5.last_error()})")
        day = nxt
    if not parts:
        return pd.DataFrame()
    df = pd.concat(parts).drop_duplicates("time_msc")
    df.index = pd.to_datetime(df["time_msc"], unit="ms", utc=True)  # server wall time as fake UTC
    return df.sort_index()


def atr_m15(sym: str, start: datetime, end: datetime) -> pd.Series:
    r = mt5.copy_rates_range(sym, mt5.TIMEFRAME_M15, start - timedelta(days=3), end)
    df = pd.DataFrame(r)
    df.index = pd.to_datetime(df["time"], unit="s", utc=True)
    prev = df["close"].shift()
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()], axis=1).max(axis=1)
    atr = tr.rolling(14).mean()
    # Value known at the close of each bar: index it by bar close time.
    atr.index = atr.index + pd.Timedelta(minutes=15)
    return atr.dropna()


def q(s: pd.Series, p: float) -> float:
    return float(np.nanquantile(s, p)) if len(s) else float("nan")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="XAUUSD")
    ap.add_argument("--days", type=int, default=14)
    args = ap.parse_args()
    connect()
    try:
        info = mt5.symbol_info(args.symbol)
        point = info.point
        end = datetime.now(UTC) + timedelta(hours=4)  # tick times are server time (UTC+2/+3): pad
        start = end - timedelta(days=args.days, hours=4)
        ticks = fetch_ticks(args.symbol, start, end)
        if ticks.empty:
            print("No ticks returned.")
            return 1
        atr = atr_m15(args.symbol, start, end)
    finally:
        mt5.shutdown()

    ticks["spread"] = ticks["ask"] - ticks["bid"]
    print(f"{args.symbol}: {len(ticks):,} ticks, server {ticks.index[0]:%Y-%m-%d %H:%M} to "
          f"{ticks.index[-1]:%Y-%m-%d %H:%M} (requested {args.days} days)")
    days_with_ticks = sorted({d.strftime('%a %m-%d') for d in ticks.index})
    print("  server days with ticks:", ", ".join(days_with_ticks))

    # One sample per minute: last spread in the minute, plus the max spread in the minute.
    m = ticks["spread"].resample("1min").agg(["last", "max", "count"]).dropna()
    m["atr"] = pd.merge_asof(m.reset_index()[["time_msc"]].rename(columns={"time_msc": "t"}),
                             atr.rename("atr").rename_axis("t").reset_index(), on="t")["atr"].to_numpy()
    m["ratio"] = m["last"] / m["atr"]
    m["ratio_max"] = m["max"] / m["atr"]
    m["utc"] = server_index_to_utc(m.index)
    m = m[m["utc"].notna()]
    m["hour"] = m["utc"].dt.hour
    m["srv_hhmm"] = m.index.strftime("%H:%M")

    def row(label: str, g: pd.DataFrame) -> str:
        return (f"{label:>7} {len(g):6d} | {q(g['last'], .5):5.2f} {q(g['last'], .9):5.2f} {q(g['last'], .99):5.2f} "
                f"| {q(g['last'], .5) / point:4.0f} {q(g['last'], .9) / point:4.0f} {q(g['last'], .99) / point:4.0f} "
                f"| {q(g['max'], .99):5.2f} | {q(g['atr'], .5):5.2f} | {q(g['ratio'], .5):5.3f} "
                f"{q(g['ratio'], .9):5.3f} {q(g['ratio'], .99):5.3f} | {q(g['ratio_max'], .99):5.3f}")

    print("\nSpread per minute sample (last tick of each minute), by UTC hour")
    print("   hour  mins  |   USD med   p90   p99 | pts med p90  p99 | maxp99 | ATR15 |"
          " sprd/ATR med  p90   p99 | max/ATR p99")
    for h, g in m.groupby("hour"):
        print(row(f"{h:02d}", g))
    print(row("ALL", m))

    tick_q = ticks["spread"].quantile([.5, .9, .99, .999])
    print(f"\nTick-weighted spread USD: median {tick_q[.5]:.2f}, p90 {tick_q[.9]:.2f}, p99 {tick_q[.99]:.2f}, "
          f"p99.9 {tick_q[.999]:.2f}, max {ticks['spread'].max():.2f}")

    # Around the daily break (server 23:00 to 01:00).
    print("\nAround the daily break (server time), per-minute last spread median / p90 / max-in-minute p99:")
    for lo, hi in (("22:00", "22:29"), ("22:30", "22:49"), ("22:50", "22:59"), ("00:00", "00:14"),
                   ("01:00", "01:04"), ("01:05", "01:14"), ("01:15", "01:59"), ("02:00", "02:59")):
        g = m[(m["srv_hhmm"] >= lo) & (m["srv_hhmm"] <= hi)]
        if len(g):
            print(f"  {lo}-{hi}: n={len(g):4d} med {q(g['last'], .5):.2f} p90 {q(g['last'], .9):.2f} "
                  f"maxp99 {q(g['max'], .99):.2f}  ratio med {q(g['ratio'], .5):.3f} p90 {q(g['ratio'], .9):.3f}")

    # Widest minutes (news spikes and the break edges).
    print("\nTop 15 widest minutes (max spread in minute):")
    for ts, r in m.sort_values("max", ascending=False).head(15).iterrows():
        print(f"  server {ts:%a %m-%d %H:%M}  UTC {r['utc']:%H:%M}  max {r['max']:.2f}  last {r['last']:.2f}  "
              f"ATR {r['atr']:.2f}  max/ATR {r['ratio_max']:.3f}")

    # Candidate limits: share of minutes blocked (using last spread of the minute).
    london_ny = m[(m["hour"] >= 7) & (m["hour"] < 20)]
    print("\nCandidate limits, share of minutes blocked (all hours / 07-20 UTC):")
    for ra in (0.05, 0.08, 0.10, 0.15):
        for cap in (0.40, 0.50, 0.60):
            blk_all = ((m["ratio"] > ra) | (m["last"] > cap)).mean()
            blk_day = ((london_ny["ratio"] > ra) | (london_ny["last"] > cap)).mean()
            print(f"  max_spread_atr={ra:.2f} max_spread_price={cap:.2f}: {blk_all:6.2%} / {blk_day:6.2%}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
