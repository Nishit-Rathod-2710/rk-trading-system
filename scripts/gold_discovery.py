"""Phase G0: read the broker's XAUUSD spec, account margin mode and gold trading hours.

READ-ONLY: it never places, checks, modifies or closes orders. The only trade-related calls are
order_calc_margin and order_calc_profit, which are pure calculations.

It talks to MetaTrader5 directly (credentials from .env) so it does not depend on fxbot internals.
Trading hours: the MetaTrader5 Python API has no session call, so the daily break and the weekly
close / open are inferred from gaps in M1 bar timestamps over the last few weeks.

Run:  .venv\\Scripts\\python.exe scripts\\gold_discovery.py [--symbol XAUUSD] [--days 28]
"""

from __future__ import annotations

import argparse
import os
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import MetaTrader5 as mt5
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
NEW_YORK = ZoneInfo("America/New_York")
SERVER_SHIFT = timedelta(hours=7)  # MetaQuotes-Demo server time = New York + 7h (see fxbot/timeutil.py)
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
MARGIN_MODES = {0: "RETAIL_NETTING", 1: "EXCHANGE", 2: "RETAIL_HEDGING"}
SWAP_MODES = {0: "DISABLED", 1: "POINTS", 2: "CURRENCY_SYMBOL", 3: "CURRENCY_MARGIN", 4: "CURRENCY_DEPOSIT",
              5: "INTEREST_CURRENT", 6: "INTEREST_OPEN", 7: "REOPEN_CURRENT", 8: "REOPEN_BID"}
SWAP_DAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
TRADE_MODES = {0: "DISABLED", 1: "LONGONLY", 2: "SHORTONLY", 3: "CLOSEONLY", 4: "FULL"}
EXEC_MODES = {0: "REQUEST", 1: "INSTANT", 2: "MARKET", 3: "EXCHANGE"}
CALC_MODES = {0: "FOREX", 1: "FUTURES", 2: "CFD", 3: "CFDINDEX", 4: "CFDLEVERAGE", 5: "FOREX_NO_LEVERAGE"}


def server_to_utc(dt: datetime) -> datetime:
    naive_ny = dt.replace(tzinfo=None) - SERVER_SHIFT
    return naive_ny.replace(tzinfo=NEW_YORK).astimezone(UTC)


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


def filling_names(mask: int) -> str:
    names = [n for bit, n in ((1, "FOK"), (2, "IOC"), (4, "RETURN")) if mask & bit]
    return "+".join(names) or "none"


def print_account() -> None:
    a = mt5.account_info()
    mm = MARGIN_MODES.get(a.margin_mode, str(a.margin_mode))
    demo = a.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO
    print("ACCOUNT")
    print(f"  login={a.login} server={a.server} company={a.company} {'DEMO' if demo else 'LIVE <-- WARNING'}")
    print(f"  margin_mode={a.margin_mode} ({mm})  leverage=1:{a.leverage}  currency={a.currency}")
    print(f"  balance={a.balance:.2f} equity={a.equity:.2f} free_margin={a.margin_free:.2f}")
    print(f"  margin_so_call={a.margin_so_call} margin_so_so={a.margin_so_so} so_mode={a.margin_so_mode}")
    if a.margin_mode == 2:
        print("  -> HEDGING: several independent positions on one symbol are allowed (N = 5 is possible).")
    else:
        print("  -> NETTING/EXCHANGE: one net position per symbol only (bot must force N = 1).")


def print_spec(sym: str) -> None:
    if not mt5.symbol_select(sym, True):
        raise SystemExit(f"symbol_select({sym}) failed: {mt5.last_error()}")
    s = mt5.symbol_info(sym)
    t = mt5.symbol_info_tick(sym)
    print(f"\nSYMBOL {sym}  ({s.description}, path {s.path})")
    print(f"  digits={s.digits} point={s.point} tick_size={s.trade_tick_size} tick_value={s.trade_tick_value}")
    print(f"  contract_size={s.trade_contract_size} base={s.currency_base} profit={s.currency_profit} "
          f"margin_ccy={s.currency_margin}")
    print(f"  volume min={s.volume_min} max={s.volume_max} step={s.volume_step} limit={s.volume_limit}")
    print(f"  stops_level={s.trade_stops_level} pts  freeze_level={s.trade_freeze_level} pts")
    print(f"  filling_mode={s.filling_mode} ({filling_names(s.filling_mode)})  "
          f"exec={EXEC_MODES.get(s.trade_exemode, s.trade_exemode)}  "
          f"trade_mode={TRADE_MODES.get(s.trade_mode, s.trade_mode)}  "
          f"calc_mode={CALC_MODES.get(s.trade_calc_mode, s.trade_calc_mode)}")
    print(f"  order_mode={s.order_mode} expiration_mode={s.expiration_mode} spread_float={s.spread_float} "
          f"current spread={s.spread} pts")
    print(f"  swap_mode={s.swap_mode} ({SWAP_MODES.get(s.swap_mode, '?')})  swap_long={s.swap_long}  "
          f"swap_short={s.swap_short}  triple swap day={SWAP_DAYS[s.swap_rollover3days]} "
          f"({s.swap_rollover3days})")
    print(f"  margin_initial={s.margin_initial} margin_maintenance={s.margin_maintenance} "
          f"margin_hedged={s.margin_hedged} margin_hedged_use_leg={s.margin_hedged_use_leg}")
    if t is None:
        print("  no tick (market closed?)")
        return
    tick_time = datetime.fromtimestamp(t.time, UTC)
    print(f"  last tick server={tick_time:%Y-%m-%d %H:%M:%S} utc={server_to_utc(tick_time):%Y-%m-%d %H:%M:%S} "
          f"bid={t.bid} ask={t.ask} spread={t.ask - t.bid:.2f} USD")
    m = mt5.order_calc_margin(mt5.ORDER_TYPE_BUY, sym, 1.0, t.ask)
    ms = mt5.order_calc_margin(mt5.ORDER_TYPE_SELL, sym, 1.0, t.bid)
    p = mt5.order_calc_profit(mt5.ORDER_TYPE_BUY, sym, 1.0, t.ask, t.ask + 1.0)
    p01 = mt5.order_calc_profit(mt5.ORDER_TYPE_BUY, sym, 0.01, t.ask, t.ask + 1.0)
    print(f"  order_calc_margin 1.0 lot BUY @ {t.ask} = {m}   SELL @ {t.bid} = {ms}")
    print(f"  order_calc_profit 1.0 lot +1.00 USD move = {p}   0.01 lot = {p01}")
    if s.swap_mode == 1 and p:
        # Points swap: value per lot per night = swap_points * point * (profit per 1 USD per lot).
        print(f"  swap per 1.0 lot per night: long={s.swap_long * s.point * p:.2f} USD  "
              f"short={s.swap_short * s.point * p:.2f} USD (x3 on {SWAP_DAYS[s.swap_rollover3days]})")


def fmt(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def infer_hours(sym: str, days: int) -> None:
    end = datetime.now(UTC) + timedelta(days=1)  # bar times are server time; pad for the offset
    start = end - timedelta(days=days + 1)
    rates = mt5.copy_rates_range(sym, mt5.TIMEFRAME_M1, start, end)
    if rates is None or len(rates) == 0:
        print(f"\nHOURS: no M1 bars ({mt5.last_error()})")
        return
    times = [datetime.fromtimestamp(int(x), UTC) for x in rates["time"]]
    print(f"\nTRADING HOURS (inferred from {len(times)} M1 bars, server {times[0]:%Y-%m-%d %H:%M} "
          f"to {times[-1]:%Y-%m-%d %H:%M})")
    intraday: dict[str, list] = defaultdict(list)
    weekly = []
    for a, b in zip(times, times[1:], strict=False):
        gap = (b - a).total_seconds() / 60
        if gap <= 5:
            continue  # ordinary missing minutes
        last_open = a + timedelta(minutes=1)  # first minute with no bar
        if gap > 24 * 60:
            weekly.append((a, b))
        else:
            intraday[WEEKDAYS[last_open.weekday()]].append((last_open, b))
    print("  Intraday gaps > 5 min (server time; break = from first missing minute to first bar after):")
    pattern = Counter()
    for wd in WEEKDAYS:
        for s0, e0 in intraday.get(wd, []):
            key = (s0.strftime("%H:%M"), e0.strftime("%H:%M"))
            pattern[key] += 1
            print(f"    {wd} {s0:%Y-%m-%d}  server {s0:%H:%M} -> {e0:%H:%M}  "
                  f"UTC {server_to_utc(s0):%H:%M} -> {server_to_utc(e0):%H:%M}  ({(e0 - s0).seconds // 60} min)")
    print("  Most common break windows (server):", pattern.most_common(5))
    print("  Weekend gaps:")
    for a, b in weekly:
        print(f"    last bar {WEEKDAYS[a.weekday()]} {a:%Y-%m-%d %H:%M} server ({server_to_utc(a):%H:%M} UTC)  "
              f"first bar {WEEKDAYS[b.weekday()]} {b:%Y-%m-%d %H:%M} server ({server_to_utc(b):%H:%M} UTC)")
    # Daily first / last bar per weekday (to catch shortened days without a full gap).
    first_last: dict[str, list] = defaultdict(list)
    by_day: dict = defaultdict(list)
    for x in times:
        by_day[x.date()].append(x)
    for d, xs in sorted(by_day.items()):
        first_last[WEEKDAYS[d.weekday()]].append((xs[0].strftime("%H:%M"), xs[-1].strftime("%H:%M"), len(xs)))
    print("  Per server day: first bar / last bar / bar count")
    for wd in WEEKDAYS:
        if first_last.get(wd):
            print(f"    {wd}: " + ", ".join(f"{first}-{last}({n})" for first, last, n in first_last[wd]))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="XAUUSD")
    ap.add_argument("--days", type=int, default=28)
    args = ap.parse_args()
    connect()
    try:
        print_account()
        print_spec(args.symbol)
        infer_hours(args.symbol, args.days)
    finally:
        mt5.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
