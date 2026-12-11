"""Open-position management logic, shared by the backtester and the live trade manager.

Prices: MT5 bars are BID prices. A buy is entered at ASK and exits at BID; a sell is entered at
BID and exits at ASK (= bid + spread). Broker-side SL/TP trigger on those sides too.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from fxbot.config import TradeMgmtCfg

# Stop moves after which the trade is safe (stop at the entry or better) and the trailing stop may start.
SAFE_SL_REASONS = frozenset({"breakeven", "lock_profit"})


@dataclass
class Position:
    symbol: str
    direction: str  # buy | sell
    entry: float
    sl: float
    tp: float
    volume: float
    open_time: datetime  # server time
    risk_amount: float  # money at risk at entry
    initial_sl: float = 0.0
    breakeven_done: bool = False
    partial_done: bool = False  # part of the position was already closed ("book half")
    realised: float = 0.0  # money booked by partial closes (backtest)
    signal_id: str | None = None
    jev_action: str | None = None
    rule_score: float | None = None
    reasons: list[str] = field(default_factory=list)
    sl_history: list[tuple[datetime, float, str]] = field(default_factory=list)

    def __post_init__(self):
        if not self.initial_sl:
            self.initial_sl = self.sl

    @property
    def sign(self) -> int:
        return 1 if self.direction == "buy" else -1

    @property
    def initial_risk_distance(self) -> float:
        return abs(self.entry - self.initial_sl)


@dataclass(frozen=True)
class Bar:
    time: datetime  # server time of the bar open
    open: float
    high: float
    low: float
    close: float
    spread: float  # in price units
    st_dir: int = 0
    atr: float = 0.0


@dataclass(frozen=True)
class Exit:
    price: float
    reason: str  # sl | tp | breakeven | trailing | time | supertrend_flip | manual


@dataclass(frozen=True)
class Decision:
    new_sl: float | None = None
    sl_reason: str | None = None
    close_reason: str | None = None
    partial_fraction: float | None = None  # close this share of the position now (profit booking)


def partial_volume(volume: float, fraction: float, step: float, vmin: float) -> float:
    """Lots to close for a partial close, rounded down to the volume step. 0 when the closed part or the part
    left would be below the minimum lot (then the position is kept whole)."""
    if step <= 0:
        return 0.0
    part = round(math.floor(volume * fraction / step + 1e-9) * step, 8)
    rest = round(volume - part, 8)
    return part if part >= vmin - 1e-9 and rest >= vmin - 1e-9 else 0.0


def intrabar_exit(pos: Position, bar: Bar) -> Exit | None:
    """SL/TP hits inside the bar. If both are touched in one bar, assume SL first (conservative).
    Gaps through a level fill at the bar open."""
    sl_kind = pos.sl_history[-1][2] if pos.sl_history else "sl"  # sl | breakeven | trailing
    if pos.direction == "buy":
        if bar.open <= pos.sl:
            return Exit(bar.open, sl_kind)
        if bar.open >= pos.tp:
            return Exit(bar.open, "tp")
        if bar.low <= pos.sl:
            return Exit(pos.sl, sl_kind)
        if bar.high >= pos.tp:
            return Exit(pos.tp, "tp")
    else:
        ask_open, ask_high, ask_low = bar.open + bar.spread, bar.high + bar.spread, bar.low + bar.spread
        if ask_open >= pos.sl:
            return Exit(ask_open, sl_kind)
        if ask_open <= pos.tp:
            return Exit(ask_open, "tp")
        if ask_high >= pos.sl:
            return Exit(pos.sl, sl_kind)
        if ask_low <= pos.tp:
            return Exit(pos.tp, "tp")
    return None


def exit_price_at_close(pos: Position, bar: Bar) -> float:
    return bar.close if pos.direction == "buy" else bar.close + bar.spread


def on_bar_close(pos: Position, bar: Bar, now: datetime, cfg: TradeMgmtCfg, be_buffer: float = 0.0) -> Decision:
    """Decide management actions at a bar close: time exit, Supertrend flip exit, partial profit booking,
    profit lock (stop above the entry), breakeven, trailing. The trailing stop starts once the stop is at breakeven
    or better (after the partial close, the profit lock or the breakeven move) and only ever moves in the trade's
    favour."""
    if now - pos.open_time >= timedelta(hours=cfg.max_trade_duration_hours):
        return Decision(close_reason="time")
    if cfg.exit_on_supertrend_flip and bar.st_dir == -pos.sign:
        return Decision(close_reason="supertrend_flip")

    price = exit_price_at_close(pos, bar)
    gain = (price - pos.entry) * pos.sign
    r = pos.initial_risk_distance
    new_sl = None
    reason = None
    pc = cfg.partial
    lk = cfg.lock_profit
    if pc.enabled and not pos.partial_done and r > 0 and gain >= pc.at_r * r:
        # Book part of the profit and make the rest risk-free in one step (trailing starts next bar). With the
        # profit lock on (and already reached), the stop goes to the locked level instead of plain breakeven.
        locked = lk.enabled and gain >= lk.at_r * r
        be = pos.entry + pos.sign * ((lk.lock_r * r if locked else 0.0) + be_buffer)
        better = (be - pos.sl) * pos.sign > 0
        return Decision(new_sl=be if better else None, sl_reason="breakeven" if better else None,
                        partial_fraction=pc.fraction)
    if lk.enabled and not pos.breakeven_done and r > 0 and gain >= lk.at_r * r:
        # Client point 4: the first stop move is above the entry (a small locked profit), then trailing starts.
        lock = pos.entry + pos.sign * (lk.lock_r * r + be_buffer)
        if (lock - pos.sl) * pos.sign > 0 and (price - lock) * pos.sign > 0:
            new_sl, reason = lock, "lock_profit"
    if new_sl is None and not pos.breakeven_done and r > 0 and gain >= cfg.breakeven_at_r * r:
        be = pos.entry + pos.sign * be_buffer
        if (be - pos.sl) * pos.sign > 0:
            new_sl, reason = be, "breakeven"
    if cfg.trailing.enabled and bar.atr > 0 and pos.breakeven_done:
        trail = price - pos.sign * cfg.trailing.atr_mult * bar.atr
        base = new_sl if new_sl is not None else pos.sl
        if (trail - base) * pos.sign > 0:
            new_sl, reason = trail, "trailing"
    return Decision(new_sl=new_sl, sl_reason=reason)


def apply_decision_sl(pos: Position, d: Decision, now: datetime) -> None:
    if d.partial_fraction is not None:
        pos.partial_done = True
        pos.breakeven_done = True  # the stop is at breakeven (or already better), so trailing may start
    if d.new_sl is None:
        return
    pos.sl = d.new_sl
    if d.sl_reason in SAFE_SL_REASONS:
        pos.breakeven_done = True
    pos.sl_history.append((now, d.new_sl, d.sl_reason or ""))
