"""Market data helpers: bars, ticks, symbol specs and bar-close detection.

Note on time: MT5 bar and tick times are broker *server* time encoded as epoch seconds.
``estimate_server_utc_offset`` derives the offset so news times (UTC) can be compared.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import MetaTrader5 as mt5
import pandas as pd

from fxbot.mt5.gateway import MT5Error, MT5Gateway

TIMEFRAMES = {
    "M1": mt5.TIMEFRAME_M1,
    "M5": mt5.TIMEFRAME_M5,
    "M15": mt5.TIMEFRAME_M15,
    "M30": mt5.TIMEFRAME_M30,
    "H1": mt5.TIMEFRAME_H1,
    "H4": mt5.TIMEFRAME_H4,
    "D1": mt5.TIMEFRAME_D1,
}
TF_MINUTES = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240, "D1": 1440}


@dataclass(frozen=True)
class SymbolSpec:
    name: str
    digits: int
    point: float
    tick_size: float
    tick_value: float  # value of one tick move for 1.0 lot, in account currency
    volume_min: float
    volume_max: float
    volume_step: float
    stops_level: int  # minimum SL/TP distance in points
    filling_mode: int  # bitmask of allowed filling modes
    contract_size: float
    currency_base: str
    currency_profit: str
    trade_allowed: bool

    @classmethod
    def from_info(cls, i) -> SymbolSpec:
        return cls(
            name=i.name,
            digits=i.digits,
            point=i.point,
            tick_size=i.trade_tick_size,
            tick_value=i.trade_tick_value,
            volume_min=i.volume_min,
            volume_max=i.volume_max,
            volume_step=i.volume_step,
            stops_level=i.trade_stops_level,
            filling_mode=i.filling_mode,
            contract_size=i.trade_contract_size,
            currency_base=i.currency_base,
            currency_profit=i.currency_profit,
            trade_allowed=i.trade_mode == mt5.SYMBOL_TRADE_MODE_FULL,
        )


def rates_to_frame(rates) -> pd.DataFrame:
    df = pd.DataFrame(rates)
    if df.empty:
        return df
    df["time"] = pd.to_datetime(df["time"], unit="s", utc=True)  # server time, labelled UTC
    return df.set_index("time")[["open", "high", "low", "close", "tick_volume", "spread", "real_volume"]]


class MarketData:
    def __init__(self, gw: MT5Gateway):
        self.gw = gw

    def ensure_symbol_sync(self, symbol: str) -> SymbolSpec:
        if not self.gw.call_sync("symbol_select", symbol, True):
            raise MT5Error(f"symbol_select failed for {symbol}: {self.gw.last_error_sync()}")
        info = self.gw.call_sync("symbol_info", symbol)
        if info is None:
            raise MT5Error(f"symbol_info unavailable for {symbol}")
        return SymbolSpec.from_info(info)

    def bars_sync(self, symbol: str, tf: str, count: int, include_forming: bool = False) -> pd.DataFrame:
        rates = self.gw.call_sync("copy_rates_from_pos", symbol, TIMEFRAMES[tf], 0, count + 1)
        if rates is None:
            raise MT5Error(f"copy_rates_from_pos failed for {symbol} {tf}: {self.gw.last_error_sync()}")
        df = rates_to_frame(rates)
        return df if include_forming else df.iloc[:-1]

    async def bars(self, symbol: str, tf: str, count: int, include_forming: bool = False) -> pd.DataFrame:
        rates = await self.gw.call("copy_rates_from_pos", symbol, TIMEFRAMES[tf], 0, count + 1)
        if rates is None:
            raise MT5Error(f"copy_rates_from_pos failed for {symbol} {tf}")
        df = rates_to_frame(rates)
        return df if include_forming else df.iloc[:-1]

    def bars_range_sync(self, symbol: str, tf: str, start: datetime, end: datetime) -> pd.DataFrame:
        rates = self.gw.call_sync("copy_rates_range", symbol, TIMEFRAMES[tf], start, end)
        if rates is None:
            raise MT5Error(f"copy_rates_range failed for {symbol} {tf}: {self.gw.last_error_sync()}")
        return rates_to_frame(rates)

    async def tick(self, symbol: str):
        return await self.gw.call("symbol_info_tick", symbol)

    def estimate_server_utc_offset_sync(self, symbol: str) -> timedelta | None:
        """Server time minus UTC, rounded to 30 min. Only reliable while the market is live."""
        t = self.gw.call_sync("symbol_info_tick", symbol)
        if t is None or not t.time:
            return None
        diff = t.time - datetime.now(UTC).timestamp()
        if abs(diff) > 14 * 3600 + 1800:  # stale tick (weekend), cannot estimate
            return None
        half_hours = round(diff / 1800)
        return timedelta(minutes=30 * half_hours)


class BarCloseTracker:
    """Reports when a new closed bar appears for (symbol, timeframe)."""

    def __init__(self):
        self._last: dict[tuple[str, str], pd.Timestamp] = {}

    def update(self, symbol: str, tf: str, last_closed_time: pd.Timestamp) -> bool:
        key = (symbol, tf)
        prev = self._last.get(key)
        self._last[key] = last_closed_time
        return prev is not None and last_closed_time > prev
