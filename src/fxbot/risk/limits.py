"""Account-level risk limits, checked before every new entry.

These are hard rules in code. Neither Jev nor Telegram can bypass them.

Gold runs several positions on one symbol, so instead of "one position per symbol" the caps are: N positions per
symbol, a total open-risk cap (sum of what every open position loses if its SL is hit now, as % of equity), a
minimum distance between entries, and an optional same-direction-only rule. The forex per-currency exposure cap is
still available (``max_positions_per_currency``) but off for gold.

Client rules (2 Dec 2026): at most 3 trades a day; the day's loss may not pass 5% of the day-start equity, so a new
trade's risk is also capped by what is left of that 5% after today's loss and the open trades' risk
(``remaining_risk_pct``); 2 losing trades in a row on one day stop entries for that day
(``max_losses_in_row_per_day``); 5 losing trades in one week stop entries until next week
(``max_losses_per_week``, the system needs a review).

Scale-in (29 Dec 2026), for bot trades only (trades placed by hand are neither counted nor held back): at most
``max_bot_positions`` open at once, ``max_total_bot_lots`` in total, and with ``scale_in_only_in_profit`` a further one
only while every open bot trade on the symbol is in profit.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Literal

from fxbot.config import RiskCfg, SessionCfg
from fxbot.timeutil import server_to_utc

LimitAction = Literal["none", "pause_until_tomorrow", "pause_until_next_week", "kill_switch"]


@dataclass(frozen=True)
class OpenPosition:
    symbol: str
    direction: str
    base: str = ""
    quote: str = ""
    risk_pct: float = 0.0  # loss if the SL is hit now, % of equity (0 once the SL is at breakeven or better)
    entry: float = 0.0
    opened_at: datetime | None = None
    ticket: int | None = None
    volume: float = 0.0
    manual: bool = False  # placed by hand: outside the bot scale-in rules
    in_profit: bool | None = None  # at the price it would close at now; None = unknown, counts as not in profit
    drop_pct: float | None = None  # what equity loses from now if the SL is hit (open profit included), % of equity


@dataclass
class AccountState:
    equity: float
    day_start_equity: float
    peak_equity: float
    initial_equity: float
    trades_today: int
    open_positions: list[OpenPosition] = field(default_factory=list)
    consecutive_losses: int = 0
    last_loss_time: datetime | None = None
    losses_in_row_today: int = 0  # losing trades in a row among those closed today (server day)
    losses_this_week: int = 0  # losing trades closed this week (Mon to Fri, server time)


@dataclass(frozen=True)
class LimitCheck:
    ok: bool
    reason: str
    action: LimitAction = "none"


def daily_loss_pct(a: AccountState) -> float:
    return max(0.0, (a.day_start_equity - a.equity) / a.day_start_equity * 100) if a.day_start_equity else 0.0


def total_drawdown_pct(a: AccountState) -> float:
    """Drawdown from the higher of initial and peak equity."""
    ref = max(a.peak_equity, a.initial_equity)
    return max(0.0, (ref - a.equity) / ref * 100) if ref else 0.0


def open_risk_pct(a: AccountState) -> float:
    """Total open risk: what all open positions together lose if every SL is hit now, % of equity."""
    return sum(p.risk_pct for p in a.open_positions)


def daily_loss_room_pct(a: AccountState, cfg: RiskCfg) -> float:
    """How much more the account may lose today if every open stop and the new trade's stop are hit: the daily loss
    limit minus today's loss so far minus the open risk (never negative).

    Open profit can hide a loss that was already booked today: equity looks fine, but the profit is gone once the stops
    are hit. So when every position's ``drop_pct`` is known, the room is also measured from the equity that would be
    left with every open stop hit, and the smaller of the two counts."""
    room = cfg.max_daily_loss_pct - daily_loss_pct(a) - open_risk_pct(a)
    if a.day_start_equity and all(p.drop_pct is not None for p in a.open_positions):
        day_change = (a.day_start_equity - a.equity) / a.day_start_equity * 100  # below 0 = the day is up
        room = min(room, cfg.max_daily_loss_pct - day_change - sum(p.drop_pct for p in a.open_positions))
    return max(0.0, room)


def remaining_risk_pct(a: AccountState, cfg: RiskCfg) -> float:
    """Risk budget left for a new trade (never negative): the open-risk cap and the daily loss room."""
    return max(0.0, min(cfg.max_total_open_risk_pct - open_risk_pct(a), daily_loss_room_pct(a, cfg)))


def bot_lots_left(a: AccountState, cfg: RiskCfg) -> float | None:
    """Lots a new bot trade may still use under ``max_total_bot_lots`` (None = no such limit)."""
    if cfg.max_total_bot_lots is None:
        return None
    return max(0.0, round(cfg.max_total_bot_lots - sum(p.volume for p in a.open_positions if not p.manual), 8))


def check_scale_in(a: AccountState, symbol: str, cfg: RiskCfg) -> LimitCheck:
    """The scale-in rules for one more bot trade (see the module docstring)."""
    bots = [p for p in a.open_positions if not p.manual]
    if cfg.max_bot_positions is not None and len(bots) >= cfg.max_bot_positions:
        return LimitCheck(False, f"{len(bots)} open bot trades, limit {cfg.max_bot_positions}")
    left = bot_lots_left(a, cfg)
    if left is not None and left <= 1e-9:
        return LimitCheck(False, f"open bot trades already use the {cfg.max_total_bot_lots} lot total")
    if cfg.scale_in_only_in_profit:
        waiting = [p for p in bots if p.symbol == symbol and not p.in_profit]
        if waiting:
            return LimitCheck(False, f"scale-in: {len(waiting)} of {len(bots)} open bot trade(s) not in profit yet")
    return LimitCheck(True, "ok")


def _in_window(t: time, start: time, end: time) -> bool:
    return start <= t <= end if start <= end else (t >= start or t <= end)


def _in_break(t: time, start: time, end: time) -> bool:
    """Like ``_in_window`` but the end is exclusive: trading resumes at ``end``. Handles midnight crossing."""
    return start <= t < end if start <= end else (t >= start or t < end)


def in_daily_break(server_now: datetime, s: SessionCfg) -> bool:
    """Inside the configured daily break (closed market plus the noisy reopen minutes)."""
    return s.daily_break_start is not None and s.daily_break_end is not None and \
        _in_break(server_now.time(), s.daily_break_start, s.daily_break_end)


def session_block(server_now: datetime, s: SessionCfg) -> str | None:
    """Reason new entries are blocked by the clock (server time), or None."""
    t = server_now.time()
    if in_daily_break(server_now, s):
        return f"daily break ({s.daily_break_start:%H:%M} to {s.daily_break_end:%H:%M} server time)"
    if s.rollover_start is not None and s.rollover_end is not None and \
            _in_window(t, s.rollover_start, s.rollover_end):
        return "rollover window"
    wd = server_now.weekday()
    if wd == 4 and server_now.hour >= s.friday_cutoff_hour:
        return "Friday cutoff before the weekend"
    if wd == 0 and server_now.hour < s.monday_start_hour:
        return "Monday open (thin liquidity)"
    if wd >= 5:
        return "weekend"
    if s.entry_utc_start is not None and s.entry_utc_end is not None:
        h = server_to_utc(server_now).hour
        if not (s.entry_utc_start <= h < s.entry_utc_end):
            return f"outside entry hours ({s.entry_utc_start}:00 to {s.entry_utc_end}:00 UTC)"
    return None


def check_account(a: AccountState, cfg: RiskCfg) -> LimitCheck:
    """Account-wide checks. Returns the first failure, with the action the system must take."""
    dd = total_drawdown_pct(a)
    if dd >= cfg.max_total_drawdown_pct:
        return LimitCheck(False, f"total drawdown {dd:.2f}% hit the {cfg.max_total_drawdown_pct}% limit",
                          "kill_switch")
    dl = daily_loss_pct(a)
    if dl >= cfg.max_daily_loss_pct:
        return LimitCheck(False, f"daily loss {dl:.2f}% hit the {cfg.max_daily_loss_pct}% limit",
                          "pause_until_tomorrow")
    if cfg.max_losses_per_week is not None and a.losses_this_week >= cfg.max_losses_per_week:
        return LimitCheck(False, f"{a.losses_this_week} losing trades this week, limit {cfg.max_losses_per_week}: "
                                 "the system needs a review", "pause_until_next_week")
    if cfg.max_losses_in_row_per_day is not None and a.losses_in_row_today >= cfg.max_losses_in_row_per_day:
        return LimitCheck(False, f"{a.losses_in_row_today} losing trades in a row today, limit "
                                 f"{cfg.max_losses_in_row_per_day}", "pause_until_tomorrow")
    if a.trades_today >= cfg.max_trades_per_day:
        return LimitCheck(False, f"{a.trades_today} trades today, limit {cfg.max_trades_per_day}")
    if len(a.open_positions) >= cfg.max_open_positions:
        return LimitCheck(False, f"{len(a.open_positions)} open positions, limit {cfg.max_open_positions}")
    return LimitCheck(True, "ok")


def check_new_trade(
    a: AccountState, symbol: str, base: str, quote: str, cfg: RiskCfg, now: datetime,
    direction: str | None = None, entry: float | None = None, atr: float | None = None, manual: bool = False,
) -> LimitCheck:
    """All limits for one new entry. ``direction``, ``entry`` and ``atr`` enable the same-direction and spacing
    rules; callers that do not know them yet (the backtester) skip those two. ``manual``: a trade placed by hand, which
    the bot scale-in rules do not hold back."""
    acct = check_account(a, cfg)
    if not acct.ok:
        return acct
    if not manual:
        scale = check_scale_in(a, symbol, cfg)
        if not scale.ok:
            return scale
    same = [p for p in a.open_positions if p.symbol == symbol]
    if len(same) >= cfg.max_positions_per_symbol:
        return LimitCheck(False, f"{len(same)} open {symbol} positions, limit {cfg.max_positions_per_symbol}")
    if direction is not None and cfg.same_direction_only:
        other = [p for p in same if p.direction != direction]
        if other:
            return LimitCheck(False, f"an open {symbol} {other[0].direction} position exists and "
                                     f"same_direction_only is on")
    orisk = open_risk_pct(a)
    if orisk >= cfg.max_total_open_risk_pct - 1e-9:
        return LimitCheck(False, f"open risk {orisk:.2f}% is at the {cfg.max_total_open_risk_pct}% cap")
    room = daily_loss_room_pct(a, cfg)
    if room <= 1e-9:
        return LimitCheck(False, f"no daily loss room left: today's loss {daily_loss_pct(a):.2f}% plus open risk "
                                 f"{orisk:.2f}% leaves {room:.2f}% of the {cfg.max_daily_loss_pct}% limit")
    if entry is not None and atr and cfg.min_entry_spacing_atr > 0 and same:
        # Newest open entry: by open time when known, else the last one reported.
        last = max(same, key=lambda p: p.opened_at) if all(p.opened_at for p in same) else same[-1]
        gap = abs(entry - last.entry) / atr
        if gap < cfg.min_entry_spacing_atr:
            return LimitCheck(False, f"entry only {gap:.2f} ATR from the last {symbol} entry {last.entry:.5g}, "
                                     f"need {cfg.min_entry_spacing_atr}")
    if cfg.max_positions_per_currency is not None:
        exposure = Counter()
        for p in a.open_positions:
            exposure[p.base] += 1
            exposure[p.quote] += 1
        for ccy in (base, quote):
            if exposure[ccy] >= cfg.max_positions_per_currency:
                return LimitCheck(False, f"{exposure[ccy]} open positions already involve {ccy}, "
                                         f"limit {cfg.max_positions_per_currency}")
    cd = cfg.loss_streak_cooldown
    if a.consecutive_losses >= cd.losses and a.last_loss_time is not None:
        until = a.last_loss_time + timedelta(minutes=cd.minutes)
        if now < until:
            return LimitCheck(False, f"{a.consecutive_losses} losses in a row, cooling down until "
                                     f"{until:%H:%M}")
    return LimitCheck(True, "ok")
