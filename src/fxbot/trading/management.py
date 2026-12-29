"""Open-position management logic, shared by the backtester and the live trade manager.

Prices: MT5 bars are BID prices. A buy is entered at ASK and exits at BID; a sell is entered at
BID and exits at ASK (= bid + spread). Broker-side SL/TP trigger on those sides too.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import pandas as pd

from fxbot.config import ConsolidationCfg, LiveTrailCfg, TradeMgmtCfg

# Stop moves after which the trade is safe (stop at the entry or better) and the trailing stop may start.
SAFE_SL_REASONS = frozenset({"breakeven", "lock_profit", "trailing"})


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
    can_split: bool = True  # False: too small to close a part of it (0.01 lot), so the partial rule is skipped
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
    new_tp: float | None = None  # move the target here (live trailing stop)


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
    if pc.enabled and pos.can_split and not pos.partial_done and r > 0 and gain >= pc.at_r * r:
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


def trail_gap(gain: float, cfg: LiveTrailCfg) -> float:
    """How far behind price the live stop follows at ``gain``: ``gap_start`` at ``start_profit``, narrowing in a
    straight line to ``gap_end`` at ``gap_end_profit`` and beyond."""
    done = (gain - cfg.start_profit) / (cfg.gap_end_profit - cfg.start_profit)
    return cfg.gap_start - (cfg.gap_start - cfg.gap_end) * min(1.0, max(0.0, done))


def on_live_price(pos: Position, price: float, cfg: LiveTrailCfg, move_target: bool = True) -> Decision:
    """The live trailing stop at ``price`` (the price the position would close at now). Nothing happens below
    ``start_profit``. The stop only ever moves in the trade's favour, by at least ``min_step``. ``move_target``: also
    move the fixed target out to ``target_r`` (never closer; a trade without a target keeps none)."""
    gain = (price - pos.entry) * pos.sign
    if not cfg.enabled or gain < cfg.start_profit - 1e-9:
        return Decision()
    sl = price - pos.sign * trail_gap(gain, cfg)
    better = not pos.sl or (sl - pos.sl) * pos.sign >= max(cfg.min_step, 1e-9)
    tp = None
    r = (pos.entry - pos.initial_sl) * pos.sign  # not above 0 when the first stop is unknown: leave the target alone
    if move_target and cfg.target_r is not None and r > 0 and pos.tp and math.isfinite(pos.tp):
        goal = pos.entry + pos.sign * cfg.target_r * r
        tp = goal if (goal - pos.tp) * pos.sign > 0.01 * r else None  # tolerance: the broker rounds prices
    return Decision(new_sl=sl if better else None, sl_reason="trailing" if better else None, new_tp=tp)


# Consolidation -----------------------------------------------------------------------------------------------------
def consolidation_flags(df: pd.DataFrame, cfg: ConsolidationCfg) -> pd.Series:
    """Per closed bar: the last ``bars`` bars together stayed inside ``max_range_atr`` x the ATR from just before them
    (so a quiet stretch does not shrink its own yardstick). ``df`` needs high, low and atr."""
    width = df["high"].rolling(cfg.bars).max() - df["low"].rolling(cfg.bars).min()
    return width <= cfg.max_range_atr * df["atr"].shift(cfg.bars)


def consolidation_due(flags: pd.Series, cfg: ConsolidationCfg, booked_at: pd.Timestamp | None) -> bool:
    """Price is flat at the last bar and this flat stretch was not booked yet: since the bar of the last booking, price
    must have left the range and at least ``bars`` bars must have passed."""
    if not len(flags) or not bool(flags.iloc[-1]):
        return False
    if booked_at is None:
        return True
    since = flags[flags.index > booked_at]
    return len(since) >= cfg.bars and not bool(since.all())


@dataclass(frozen=True)
class Holding:
    """One open trade as the consolidation rule sees it."""
    key: int
    profit: float  # price distance in the trade's favour (USD per ounce on gold)
    can_split: bool  # large enough to close half of it
    partial_done: bool = False
    seasoned: bool = True  # opened before the flat stretch began


def plan_consolidation(holdings: list[Holding], cfg: ConsolidationCfg) -> dict[int, str]:
    """What to do with each open trade when price goes flat: ``split`` (book half of it), ``close`` or ``protect`` (stop
    to breakeven or better). Only trades in profit by ``min_profit`` that were open before the flat stretch are touched.

      * a trade large enough to split: half of it is booked, once,
      * trades too small to split (0.01 lot): half of them are closed, rounded down, the most profitable first,
      * a single trade too small to split: stays open with its stop at breakeven or better."""
    def ready(h: Holding) -> bool:
        return h.seasoned and h.profit > 0 and h.profit >= cfg.min_profit

    out = {h.key: "split" for h in holdings if h.can_split and not h.partial_done and ready(h)}
    small = [h for h in holdings if not h.can_split and not h.partial_done]
    winners = sorted((h for h in small if ready(h)), key=lambda h: -h.profit)
    if len(small) == 1:
        out.update({h.key: "protect" for h in winners})
    else:
        out.update({h.key: "close" for h in winners[:len(small) // 2]})
    return out


def apply_decision_sl(pos: Position, d: Decision, now: datetime) -> None:
    if d.partial_fraction is not None:
        pos.partial_done = True
        pos.breakeven_done = True  # the stop is at breakeven (or already better), so trailing may start
    if d.new_tp is not None:
        pos.tp = d.new_tp
    if d.new_sl is None:
        return
    pos.sl = d.new_sl
    if d.sl_reason in SAFE_SL_REASONS:
        pos.breakeven_done = True
    pos.sl_history.append((now, d.new_sl, d.sl_reason or ""))
