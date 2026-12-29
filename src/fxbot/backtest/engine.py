"""Portfolio backtester (PLAN Phase 4).

Bar-by-bar over the union of all symbols' entry-timeframe bars. Reuses the live code paths:
rules.evaluate, risk.verification.verify, risk.limits, risk.sizing and trading.management.

Order of events for each symbol on each bar (bar opened at t, closes at t + tf):
  1. a pending order from the previous bar's signal fills at this bar's open (+ spread for buys,
     slippage against us always); it is cancelled if the open already gapped beyond SL or TP
  2. intrabar SL/TP check for open positions (SL first if both are touched)
  3. at the close: time exit, Supertrend-flip exit, breakeven / trailing
  4. at the close: look for a new signal; it becomes a pending order for the next bar
After all symbols: equity update, total-drawdown kill switch, daily-loss pause, day rollover.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta

import numpy as np
import pandas as pd

from fxbot.ai.snapshot import build_snapshot
from fxbot.config import Settings
from fxbot.mt5.market_data import TF_MINUTES, SymbolSpec
from fxbot.news.calendar import BlackoutCalendar, symbol_currencies
from fxbot.risk.limits import (
    AccountState,
    OpenPosition,
    bot_lots_left,
    check_account,
    check_new_trade,
    remaining_risk_pct,
    session_block,
)
from fxbot.risk.sizing import lot_ceiling, position_size, tick_value_at
from fxbot.risk.verification import verify
from fxbot.strategy.rules import evaluate
from fxbot.strategy.signal import CandidateSignal, RuleResult
from fxbot.timeutil import server_to_utc
from fxbot.trading.management import (
    Bar,
    Decision,
    Holding,
    Position,
    apply_decision_sl,
    consolidation_due,
    consolidation_flags,
    intrabar_exit,
    on_bar_close,
    on_live_price,
    partial_volume,
    plan_consolidation,
)

Gate = Callable[[CandidateSignal, dict], str]  # returns "full" | "half" | "skip"
# Alternative rule set: same signature as rules.evaluate(symbol, trend_df, entry_df, cfg, entry_tf)
Evaluator = Callable[..., RuleResult]
# Alternative prefilter: (entry frame, trend up per entry bar, trend down per entry bar) -> bars to evaluate
Prefilter = Callable[[pd.DataFrame, np.ndarray, np.ndarray], np.ndarray]
WINDOW = 300


@dataclass
class TradeRecord:
    symbol: str
    direction: str
    entry_time: pd.Timestamp
    exit_time: pd.Timestamp
    entry: float
    exit: float
    sl: float
    tp: float
    volume: float
    risk_amount: float
    pnl: float
    r: float
    exit_reason: str
    gate_action: str
    rule_score: float
    swap: float = 0.0  # included in pnl


@dataclass
class BacktestResult:
    trades: list[TradeRecord]
    equity: pd.Series
    initial_balance: float
    decisions: Counter
    rejects: Counter
    news_source: str
    halted_at: pd.Timestamp | None = None
    notes: list[str] = field(default_factory=list)


@dataclass
class SymbolData:
    spec: SymbolSpec
    entry: pd.DataFrame  # with indicators
    trend: pd.DataFrame  # with indicators


class Backtester:
    def __init__(
        self,
        settings: Settings,
        data: dict[str, SymbolData],
        calendar: BlackoutCalendar | None = None,
        news_source: str = "none",
        gate: Gate | None = None,
        start: pd.Timestamp | None = None,
        end: pd.Timestamp | None = None,
        enforce_kill_switch: bool = True,
        evaluator: Evaluator | None = None,
        prefilter: Prefilter | None = None,
    ):
        """``evaluator`` / ``prefilter`` swap in another rule set (default: the EMA + Fibonacci rules).
        A prefilter must only drop bars where the evaluator cannot give a signal."""
        self.s = settings
        self.data = data
        self.calendar = calendar
        self.news_source = news_source
        self.gate = gate
        self.start = start
        self.end = end
        self.enforce_kill_switch = enforce_kill_switch
        self.evaluator = evaluator
        self.prefilter_fn = prefilter
        self.etf = settings.timeframes.entry
        self.ttf = settings.timeframes.trend
        self.would_halt: list[pd.Timestamp] = []  # research mode: when the kill switch would have fired

    # Precompute ---------------------------------------------------------------
    def _trend_masks(self, d: SymbolData) -> tuple[np.ndarray, np.ndarray]:
        """Per entry bar: the last closed trend bar is an uptrend / a downtrend (``trend_direction`` without the
        optional slope filter, so it is a necessary condition)."""
        t = d.trend
        up = ((t["close"] > t["ema_trend"]) & (t["ema_fast"] > t["ema_slow"])).to_numpy()
        down = ((t["close"] < t["ema_trend"]) & (t["ema_fast"] < t["ema_slow"])).to_numpy()
        e = d.entry
        close_t = e.index + pd.Timedelta(minutes=TF_MINUTES[self.etf])
        cutoff = close_t - pd.Timedelta(minutes=TF_MINUTES[self.ttf])
        k = t.index.searchsorted(cutoff, side="right") - 1
        valid = k >= 0
        kk = np.where(valid, k, 0)
        return valid & up[kk], valid & down[kk]

    def _prefilter(self, d: SymbolData) -> np.ndarray:
        """Bars where a signal is possible: trend defined and a trigger candle in its direction.
        These are necessary conditions inside rules.evaluate, so skipping the rest is exact."""
        tr_up, tr_down = self._trend_masks(d)
        e = d.entry
        bull = ((e["close"] > e["open"]) & (e["close"] > e["ema_fast"])).to_numpy()
        bear = ((e["close"] < e["open"]) & (e["close"] < e["ema_fast"])).to_numpy()
        return (tr_up & bull) | (tr_down & bear)

    # Main loop -------------------------------------------------------------------
    def run(self) -> BacktestResult:
        s, risk_cfg = self.s, self.s.risk
        bt = s.backtest
        tf_delta = pd.Timedelta(minutes=TF_MINUTES[self.etf])
        syms = list(self.data)
        timeline = self.data[syms[0]].entry.index
        for sym in syms[1:]:
            timeline = timeline.union(self.data[sym].entry.index)
        if self.start is not None:
            timeline = timeline[timeline >= self.start]
        if self.end is not None:
            timeline = timeline[timeline < self.end]

        arrays, pos_maps, prefilter, atr_med = {}, {}, {}, {}
        for sym, d in self.data.items():
            e = d.entry
            arrays[sym] = {c: e[c].to_numpy() for c in ("open", "high", "low", "close", "spread", "st_dir", "atr")}
            pos_maps[sym] = e.index.get_indexer(timeline)
            if self.prefilter_fn is not None:
                prefilter[sym] = self.prefilter_fn(d.entry, *self._trend_masks(d))
            else:
                prefilter[sym] = self._prefilter(d)
            atr_med[sym] = e["atr"].rolling(100, min_periods=20).median().to_numpy()

        cons = s.trade_management.consolidation
        flat = {sym: consolidation_flags(d.entry, cons) for sym, d in self.data.items()} if cons.enabled else {}
        booked_at: dict[str, pd.Timestamp] = {}  # symbol -> bar of the last consolidation booking

        balance = bt.initial_balance
        peak = balance
        positions: dict[str, list[Position]] = {sym: [] for sym in syms}
        swap_acc: dict[int, float] = {}  # id(position) -> swap accrued so far (account currency)
        pending: dict[str, tuple[CandidateSignal, float, float, str]] = {}
        last_close: dict[str, float] = {}
        trades: list[TradeRecord] = []
        decisions, rejects = Counter(), Counter()
        decided_legs: set[str] = set()
        equity_pts = np.empty(len(timeline))
        day = None
        day_start_equity = balance
        trades_today = 0
        paused_day = None
        halted_at = None
        would_halt: list[pd.Timestamp] = []
        dd_ref = balance  # peak used for the kill switch (reset after a would-be halt in research mode)
        streak: list[int] = []  # +1 win / -1 loss
        last_loss_time = None
        closes: list[tuple[pd.Timestamp, float]] = []  # (close time, P/L) for the client loss rules

        def loss_counts(now: pd.Timestamp) -> tuple[int, int]:
            """(losing trades in a row closed today, losing trades closed this week), server time."""
            week_start = (now - pd.Timedelta(days=now.weekday())).normalize()
            row, week, row_open = 0, 0, True
            for when, pnl in reversed(closes):
                if when < week_start:
                    break
                if pnl < 0:
                    week += 1
                if row_open and when.date() == now.date() and pnl < 0:
                    row += 1
                else:
                    row_open = False
            return row, week

        def point_spread(sym: str, i: int) -> float:
            spec = self.data[sym].spec
            floor = bt.spread_floor_points.get(sym, bt.min_spread_points)
            return max(float(arrays[sym]["spread"][i]), floor) * spec.point

        def money(sym: str, p: Position, price: float) -> float:
            spec = self.data[sym].spec
            return (price - p.entry) * p.sign / spec.tick_size * tick_value_at(spec, price) * p.volume

        def close_position(sym: str, p: Position, price: float, when: pd.Timestamp, reason: str) -> None:
            nonlocal balance, last_loss_time
            positions[sym].remove(p)
            swap = swap_acc.pop(id(p), 0.0)
            rest = money(sym, p, price) - bt.commission_per_lot * p.volume + swap
            balance += rest
            pnl = rest + p.realised  # the partial close was already booked into the balance
            r = pnl / p.risk_amount if p.risk_amount else 0.0
            trades.append(TradeRecord(sym, p.direction, pd.Timestamp(p.open_time), when, p.entry, price,
                                      p.initial_sl, p.tp if math.isfinite(p.tp) else 0.0, p.volume, p.risk_amount,
                                      round(pnl, 2), round(r, 3),
                                      reason, p.jev_action or "full", p.rule_score or 0.0, round(swap, 2)))
            streak.append(1 if pnl > 0 else -1)
            closes.append((when, pnl))
            if pnl <= 0:
                last_loss_time = when

        def book_partial(sym: str, p: Position, fraction: float, price: float) -> bool:
            """Close ``fraction`` of ``p`` at ``price``; the money goes to the balance at once."""
            nonlocal balance
            spec = self.data[sym].spec
            part = partial_volume(p.volume, fraction, spec.volume_step, spec.volume_min)
            if part <= 0:
                return False
            booked = money(sym, p, price) * part / p.volume - bt.commission_per_lot * part
            balance += booked
            p.realised += booked
            p.volume = round(p.volume - part, 8)
            if s.trade_management.partial.remove_tp:
                p.tp = math.inf * p.sign  # no fixed target: the rest runs on the trailing stop
            return True

        def book_flat(sym: str, bar: Bar, i: int, t: pd.Timestamp, spread_p: float, slip: float) -> None:
            """Consolidation: book part of the profit, as ``LiveManager.book_consolidation`` does."""
            cfg, spec = s.trade_management.consolidation, self.data[sym].spec
            if i < cfg.bars or not consolidation_due(flat[sym].iloc[max(0, i - 500): i + 1], cfg, booked_at.get(sym)):
                return
            began = self.data[sym].entry.index[i - cfg.bars + 1]
            lst = list(positions[sym])
            px = [bar.close if p.direction == "buy" else bar.close + spread_p for p in lst]
            plan = plan_consolidation([Holding(k, (px[k] - p.entry) * p.sign, partial_volume(
                p.volume, s.trade_management.partial.fraction, spec.volume_step, spec.volume_min) > 0, p.partial_done,
                pd.Timestamp(p.open_time) <= began) for k, p in enumerate(lst)], cfg)
            now = (t + tf_delta).to_pydatetime()
            for k, action in plan.items():
                p = lst[k]
                decisions[f"consolidation: {action}"] += 1
                if action == "close":
                    close_position(sym, p, px[k], t + tf_delta, "consolidation")
                    continue
                split = action == "split" and book_partial(sym, p, s.trade_management.partial.fraction,
                                                           px[k] - p.sign * slip)
                be = p.entry + p.sign * (spread_p + slip)
                better = (be - p.sl) * p.sign > 0
                apply_decision_sl(p, Decision(new_sl=be if better else None, sl_reason="breakeven" if better else None,
                                              partial_fraction=0.5 if split else None), now)
            if plan:
                booked_at[sym] = t

        def floating() -> float:
            tot = 0.0
            for sym, lst in positions.items():
                for p in lst:
                    tot += money(sym, p, last_close.get(sym, p.entry)) + swap_acc.get(id(p), 0.0)
            return tot

        def open_list(equity: float) -> list[OpenPosition]:
            """Open positions with their risk (loss if the SL is hit now, % of equity; 0 at breakeven or better)."""
            out = []
            for sym, lst in positions.items():
                base, quote = symbol_currencies(sym)
                for p in lst:
                    loss = -money(sym, p, p.sl)
                    pct = max(0.0, loss) / equity * 100 if equity > 0 else 0.0
                    out.append(OpenPosition(sym, p.direction, base, quote, pct, p.entry,
                                            pd.Timestamp(p.open_time).to_pydatetime(), volume=p.volume,
                                            in_profit=money(sym, p, last_close.get(sym, p.entry)) > 0,
                                            drop_pct=max(0.0, money(sym, p, last_close.get(sym, p.entry)) + loss)
                                            / equity * 100 if equity > 0 else 0.0))
            return out

        def charge_swap(old_day, new_day) -> None:
            """Swap for every position held across the server day change(s) between ``old_day`` and ``new_day``:
            one night per weekday crossed, triple on ``swap_triple_weekday``, none for Saturday and Sunday."""
            nights, dd = 0, old_day
            while dd < new_day:
                wd = dd.weekday()
                if wd < 5:
                    nights += 3 if wd == bt.swap_triple_weekday else 1
                dd += timedelta(days=1)
            if not nights:
                return
            for sym, lst in positions.items():
                long_, short_ = bt.swap_long_per_lot.get(sym, 0.0), bt.swap_short_per_lot.get(sym, 0.0)
                for p in lst:
                    per_lot = long_ if p.direction == "buy" else short_
                    if per_lot:
                        swap_acc[id(p)] = swap_acc.get(id(p), 0.0) + per_lot * p.volume * nights

        def streak_str() -> str:
            if not streak:
                return "none"
            last, n = streak[-1], 0
            for x in reversed(streak):
                if x != last:
                    break
                n += 1
            return f"{'W' if last > 0 else 'L'}{n}"

        for ti, t in enumerate(timeline):
            # Day rollover (server day): swap for positions held over the day change, then the new day's start
            if day != t.date():
                if day is not None:
                    charge_swap(day, t.date())
                day = t.date()
                day_start_equity = balance + floating()
                trades_today = 0

            for sym in syms:
                i = pos_maps[sym][ti]
                if i < 0:
                    continue
                a = arrays[sym]
                spec = self.data[sym].spec
                spread_p = point_spread(sym, i)
                slip = bt.slippage_points * spec.point
                bar = Bar(t, a["open"][i], a["high"][i], a["low"][i], a["close"][i], spread_p,
                          int(a["st_dir"][i]), float(a["atr"][i]))

                # 1. fill pending (size capped by what is left of the open-risk budget)
                if sym in pending:
                    sig, factor, eq_at_signal, action = pending.pop(sym)
                    fill = bar.open + spread_p + slip if sig.direction == "buy" else bar.open - slip
                    if (fill - sig.sl) * sig.sign <= 0 or (sig.tp - fill) * sig.sign <= 0:
                        decisions["cancelled: gapped past SL/TP"] += 1
                    else:
                        dist = abs(fill - sig.sl)
                        acct_now = AccountState(eq_at_signal, day_start_equity, peak, bt.initial_balance, trades_today,
                                                open_list(eq_at_signal))
                        caps = [c for c in (risk_cfg.max_lots, bot_lots_left(acct_now, risk_cfg)) if c is not None]
                        size = position_size(eq_at_signal, risk_cfg.risk_per_trade_pct, dist, spec,
                                             tick_value_at(spec, fill), factor,
                                             max_risk_pct=remaining_risk_pct(acct_now, risk_cfg),
                                             max_lots=lot_ceiling(eq_at_signal, risk_cfg.max_lots_per_1000_equity,
                                                                  min(caps) if caps else None))
                        if size.lots <= 0:
                            decisions["skipped: size 0 at fill"] += 1
                        else:
                            positions[sym].append(Position(sym, sig.direction, fill, sig.sl, sig.tp, size.lots,
                                                           t.to_pydatetime(), size.risk_amount, jev_action=action,
                                                           rule_score=sig.rule_score))
                            trades_today += 1
                            decisions[f"opened ({action})"] += 1
                            if "capped" in size.reason:
                                decisions["opened smaller (open-risk cap)"] += 1
                            if "lot cap" in size.reason:
                                decisions["opened smaller (lot cap)"] += 1

                # 2-3. manage open positions
                for p in list(positions[sym]):
                    ex = intrabar_exit(p, bar)
                    if ex is not None:
                        close_position(sym, p, ex.price, t + tf_delta, ex.reason)
                    else:
                        now = (t + tf_delta).to_pydatetime()
                        p.can_split = partial_volume(p.volume, s.trade_management.partial.fraction, spec.volume_step,
                                                     spec.volume_min) > 0
                        dcs = on_bar_close(p, bar, now, s.trade_management, be_buffer=spread_p + slip)
                        if dcs.close_reason:
                            px = bar.close if p.direction == "buy" else bar.close + spread_p
                            close_position(sym, p, px, t + tf_delta, dcs.close_reason)
                        else:
                            if dcs.partial_fraction is not None:
                                px = bar.close if p.direction == "buy" else bar.close + spread_p
                                if book_partial(sym, p, dcs.partial_fraction, px - p.sign * slip):
                                    decisions["partial close"] += 1
                            apply_decision_sl(p, dcs, now)
                            # Live trailing stop: live it follows every tick, here the bar close (so a bit later).
                            px = bar.close if p.direction == "buy" else bar.close + spread_p
                            apply_decision_sl(p, on_live_price(p, px, s.trade_management.live_trail), now)
                if positions[sym] and sym in flat:
                    book_flat(sym, bar, i, t, spread_p, slip)
                last_close[sym] = bar.close

                # 4. new signal at this bar's close
                if halted_at is not None or paused_day == day or sym in pending:
                    continue
                if i < WINDOW or not prefilter[sym][i]:
                    continue
                close_time = t + tf_delta
                if session_block(close_time.to_pydatetime(), risk_cfg.session):
                    rejects["session block"] += 1
                    continue
                d = self.data[sym]
                e = d.entry.iloc[i - WINDOW + 1 : i + 1]
                cutoff = close_time - pd.Timedelta(minutes=TF_MINUTES[self.ttf])
                tr = d.trend.loc[:cutoff].iloc[-WINDOW:]
                res = (self.evaluator or evaluate)(sym, tr, e, s.strategy, self.etf)
                if res.signal is None:
                    rr = res.reject_reason or "?"
                    rejects["rule score too low" if rr.startswith("rule score") else rr] += 1
                    continue
                sig = res.signal
                leg = sig.context.get("leg_id")
                if leg in decided_legs:
                    rejects["same leg already decided"] += 1
                    continue
                equity = balance + floating()
                base, quote = symbol_currencies(sym)
                row_today, week_losses = loss_counts(close_time)
                acct = AccountState(
                    equity=equity, day_start_equity=day_start_equity,
                    peak_equity=peak if self.enforce_kill_switch else dd_ref,
                    initial_equity=bt.initial_balance if self.enforce_kill_switch else dd_ref,
                    trades_today=trades_today,
                    open_positions=open_list(equity),
                    consecutive_losses=_losses(streak),
                    last_loss_time=last_loss_time.to_pydatetime() if last_loss_time is not None else None,
                    losses_in_row_today=row_today, losses_this_week=week_losses,
                )
                lim = check_new_trade(acct, sym, base, quote, risk_cfg, close_time.to_pydatetime(),
                                      direction=sig.direction, entry=sig.entry, atr=sig.atr)
                if not lim.ok:
                    rejects["limit: " + re.sub(r"[\d.:]+%?", "#", lim.reason)] += 1
                    continue
                utc_close = server_to_utc(close_time.to_pydatetime())
                blocker = self.calendar.blocker_at(utc_close) if self.calendar else None
                ver = verify(sig, spec, risk_cfg, float(a["spread"][i]), blocker,
                             min_sl_price=s.strategy.min_sl_price)
                decided_legs.add(leg)
                if not ver.passed:
                    for f in ver.failures:
                        rejects["verify: " + _short(f)] += 1
                    continue
                action = "full"
                if self.gate is not None:
                    nxt = self.calendar.next_event(sym, utc_close) if self.calendar else None
                    mins = int((nxt.time - utc_close).total_seconds() // 60) if nxt else None
                    snap = build_snapshot(sig, float(a["spread"][i]), atr_med[sym][i], mins, None, streak_str())
                    action = self.gate(sig, snap)
                    if action == "skip":
                        decisions["skipped by gate"] += 1
                        continue
                factor = (0.5 if action == "half" else 1.0) * sig.context.get("size_factor", 1.0)
                pending[sym] = (sig, factor, equity, action)

            # Portfolio checks after the bar
            equity = balance + floating()
            peak = max(peak, equity)
            equity_pts[ti] = equity
            dd_ref = max(dd_ref, equity)
            if halted_at is None:
                ref = peak if self.enforce_kill_switch else dd_ref
                init = bt.initial_balance if self.enforce_kill_switch else ref
                acct = AccountState(equity, day_start_equity, ref, init, trades_today)
                chk = check_account(acct, risk_cfg)
                if chk.action == "kill_switch" and not self.enforce_kill_switch:
                    would_halt.append(t)
                    dd_ref = equity  # research mode: note it, restart the drawdown count, keep trading
                elif chk.action == "kill_switch":
                    halted_at = t
                    for sym in syms:
                        for p in list(positions[sym]):
                            px = last_close[sym]
                            if p.direction == "sell":  # sells close at ask
                                px += point_spread(sym, max(pos_maps[sym][ti], 0))
                            close_position(sym, p, px, t + tf_delta, "kill_switch")
                    pending.clear()
                elif chk.action == "pause_until_tomorrow" and paused_day != day:
                    paused_day = day
                    decisions["daily loss pause"] += 1

        # Close anything still open at the end
        if len(timeline):
            end_t = timeline[-1] + tf_delta
            for sym in syms:
                for p in list(positions[sym]):
                    close_position(sym, p, last_close[sym], end_t, "end_of_test")
            equity_pts[-1] = balance

        swap_note = "; ".join(
            f"{k} long {bt.swap_long_per_lot.get(k, 0.0):+.2f} / short {bt.swap_short_per_lot.get(k, 0.0):+.2f} "
            "per lot per night" for k in syms if bt.swap_long_per_lot.get(k) or bt.swap_short_per_lot.get(k))
        days = "Mon Tue Wed Thu Fri Sat Sun".split()
        notes = [f"news filter: {self.news_source}",
                 ("total-drawdown kill switch enforced" if self.enforce_kill_switch else
                  f"RESEARCH MODE: kill switch not enforced; it would have fired {len(would_halt)} time(s)"
                  + (f" (first {would_halt[0]:%Y-%m-%d})" if would_halt else "")),
                 (f"swap: {swap_note}, x3 on {days[bt.swap_triple_weekday]} nights, charged at the server day change"
                  if swap_note else "swap: none configured for these symbols"),
                 f"positions: up to {risk_cfg.max_positions_per_symbol} per symbol, open-risk cap "
                 f"{risk_cfg.max_total_open_risk_pct}%, entry spacing {risk_cfg.min_entry_spacing_atr} ATR, "
                 f"same direction only {risk_cfg.same_direction_only}",
                 f"commission {bt.commission_per_lot}/lot, slippage {bt.slippage_points} pts, spread from bars "
                 f"(floor {bt.min_spread_points} pts, per symbol {dict(bt.spread_floor_points) or 'none'})",
                 "free-margin check not modelled", "currency sentiment not available historically"]
        self.would_halt = would_halt
        return BacktestResult(trades, pd.Series(equity_pts, index=timeline), bt.initial_balance, decisions,
                              rejects, self.news_source, halted_at, notes)


def _losses(streak: list[int]) -> int:
    n = 0
    for x in reversed(streak):
        if x > 0:
            break
        n += 1
    return n


def _short(failure: str) -> str:
    for key in ("spread", "stops level", "reward:risk", "opposing S/R", "opposing trend line", "trend line",
                "news blackout"):
        if key in failure:
            return key
    return failure[:30]


def trades_frame(trades: list[TradeRecord]) -> pd.DataFrame:
    return pd.DataFrame([t.__dict__ for t in trades])


def server_session(ts: pd.Timestamp) -> str:
    """Trading session of a server-time timestamp, by real UTC hour."""
    h = server_to_utc(ts.to_pydatetime()).hour
    if h < 7:
        return "Asia"
    if h < 12:
        return "London"
    if h < 16:
        return "London/NY overlap"
    if h < 21:
        return "New York"
    return "Late"


__all__ = ["Backtester", "BacktestResult", "SymbolData", "TradeRecord", "trades_frame", "server_session"]
