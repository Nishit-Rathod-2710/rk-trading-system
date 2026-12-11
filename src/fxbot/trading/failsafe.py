"""Fail-safes (PLAN Phase 8): jump detector and health watchdog logic (pure, unit-tested)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True)
class JumpEvent:
    symbol: str
    move: float  # signed price move inside the window
    atr: float
    seconds: float
    at: datetime

    @property
    def atr_multiple(self) -> float:
        return abs(self.move) / self.atr if self.atr else 0.0


class JumpDetector:
    """Flags a price move larger than ``atr_mult`` x ATR within ``window_seconds`` (per symbol, with cooldown)."""

    def __init__(self, atr_mult: float, window_seconds: int, cooldown: timedelta = timedelta(minutes=10)):
        self.atr_mult = atr_mult
        self.window = timedelta(seconds=window_seconds)
        self.cooldown = cooldown
        self._ticks: dict[str, deque[tuple[datetime, float]]] = {}
        self._last_event: dict[str, datetime] = {}

    def feed(self, symbol: str, at: datetime, price: float, atr: float, quiet: bool = False) -> JumpEvent | None:
        """``quiet``: inside the daily break / reopen window. Gold reopen quotes spike 14 to 60 USD as artefacts
        (G0), so ticks there are dropped and the window restarts: no alert, no action."""
        if quiet:
            self._ticks.pop(symbol, None)
            return None
        q = self._ticks.setdefault(symbol, deque())
        q.append((at, price))
        while q and at - q[0][0] > self.window:
            q.popleft()
        if not atr or len(q) < 2:
            return None
        lo = min(p for _, p in q)
        hi = max(p for _, p in q)
        move = price - lo if price - lo >= hi - price else price - hi
        if abs(move) < self.atr_mult * atr:
            return None
        last = self._last_event.get(symbol)
        if last and at - last < self.cooldown:
            return None
        self._last_event[symbol] = at
        span = (at - q[0][0]).total_seconds()
        q.clear()
        q.append((at, price))
        return JumpEvent(symbol, move, atr, span, at)


@dataclass
class Health:
    ok: bool
    problems: list[str]


def assess_health(mt5_connected: bool, last_tick_age_s: dict[str, float], market_open: bool,
                  max_tick_age_s: float = 300) -> Health:
    problems = []
    if not mt5_connected:
        problems.append("MT5 terminal not connected to the broker")
    if market_open and mt5_connected:
        stale = [s for s, age in last_tick_age_s.items() if age > max_tick_age_s]
        if stale and len(stale) == len(last_tick_age_s):
            problems.append(f"no price updates for {max_tick_age_s / 60:.0f}+ min on {', '.join(stale)}")
    return Health(not problems, problems)
