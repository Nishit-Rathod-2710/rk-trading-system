"""Live decision pipeline for one closed entry bar (PLAN section 2.1, steps 2 to 10).

Same rules, limits and verification as the backtester. Every candidate is stored in the ``signals``
table with its outcome, so Telegram /signals can explain each decision.

Gold runs up to N positions on one symbol: the limits see every open ticket with its current risk, the size is
capped by what is left of the open-risk cap, and ``leg_id`` still allows only one decision per setup.

Client rules (2 Dec 2026): entries at the retest (``strategy.retest``), the EMA 9 / 36 / 200, MACD and RSI checks
on every automated entry (``strategy.filters``), and the loss rules (2 losses in a row today: no more entries
today; 5 losses this week: no entries until next week). ``check_loss_rules`` pauses and alerts as soon as a closed
trade trips a loss rule; a manual /resume overrides it (only losses after the resume count again).
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta

import MetaTrader5 as mt5
from sqlalchemy import func, select, true

from fxbot.ai.jev import JevError
from fxbot.ai.jev_gate import GateVerdict, JevGate, risk_factor
from fxbot.ai.memory import load_rows, summarize, trade_memory
from fxbot.ai.memory import streak as memory_streak
from fxbot.ai.snapshot import build_snapshot, gold_context, tf_trend, trading_session
from fxbot.config import Settings
from fxbot.core.notifier import ApprovalCard, Notifier, no_telegram
from fxbot.core.state import RunState
from fxbot.indicators import add_indicators
from fxbot.logging_setup import get_logger
from fxbot.mt5.market_data import MarketData, SymbolSpec
from fxbot.news.calendar import symbol_currencies
from fxbot.news.sentiment import SentimentDecision, sentiment_filter
from fxbot.news.service import NewsService
from fxbot.risk.limits import (
    AccountState,
    LimitCheck,
    OpenPosition,
    bot_lots_left,
    check_account,
    check_new_trade,
    remaining_risk_pct,
    session_block,
)
from fxbot.risk.verification import verify
from fxbot.storage.db import Database
from fxbot.storage.models import AiVerdict, Signal, StateKV, Trade
from fxbot.strategy import filters
from fxbot.strategy.alignment import closed_trend_bars
from fxbot.strategy.research_rules import LondonParams, london_columns, london_evaluate
from fxbot.strategy.retest import cross_bar_leg, crossover_retest_evaluate, london_retest_evaluate
from fxbot.strategy.rules import evaluate, trend_direction
from fxbot.strategy.s5_rules import S5Params, s5_columns, s5_evaluate
from fxbot.strategy.setups import NAMES as SETUP_NAMES
from fxbot.strategy.setups import setup_evaluate, setup_params
from fxbot.strategy.signal import CandidateSignal
from fxbot.timeutil import server_to_utc, utc_to_server
from fxbot.trading.executor import MAGIC, Executor

log = get_logger(__name__)
BARS = 600  # enough for EMA200 warm-up plus the rule window
# Pause reasons that end by themselves at the next server day (see ``account_state``).
DAY_PAUSE_PREFIXES = ("daily loss", "loss streak")
WEEK_PAUSE_PREFIX = "weekly loss"
LOSS_RESET_KEY = "loss_rules_reset"  # time of a manual /resume over a loss-rule pause


def _aware(dt: datetime) -> datetime:
    """DB times are UTC; SQLite returns them naive."""
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def jev_text(v: GateVerdict) -> str:
    """One line with everything Jev said, e.g. for Telegram: why it skipped or sized down."""
    probs = ", ".join(f"{k} {p:.0%}" for k, p in sorted(v.decision_probs.items(), key=lambda kv: -kv[1]))
    trend = f", trend aligned {v.trend_aligned_p:.0%}" if v.trend_aligned_p is not None else ""
    chase = f", chasing {v.chasing_p:.0%}" if v.chasing_p is not None else ""
    return (f"Jev: {v.decision} ({probs}), confidence {v.confidence10}/10, news risk {v.news_risk}{trend}{chase}")


@dataclass
class Outcome:
    symbol: str
    status: str  # no_signal | skipped | approval | paper | opened | failed
    reason: str
    signal_id: int | None = None
    ticket: int | None = None
    details: dict = field(default_factory=dict)


@dataclass
class PendingApproval:
    card: ApprovalCard
    signal: CandidateSignal
    spec: SymbolSpec
    signal_id: int


class Pipeline:
    def __init__(self, settings: Settings, db: Database, state: RunState, md: MarketData, executor: Executor,
                 notifier: Notifier, news: NewsService | None = None, jev: JevGate | None = None):
        self.s = settings
        self.db = db
        self.state = state
        self.md = md
        self.ex = executor
        self.notifier = notifier
        self.news = news
        self.jev = jev
        self.specs: dict[str, SymbolSpec] = {}
        self.approvals: dict[str, PendingApproval] = {}
        self._dm_blocked: dict[str, str] = {}  # server day -> last reason the daily minimum trade was blocked

    # Account context -------------------------------------------------------------
    def _kv(self, key: str) -> dict | None:
        with self.db.session() as s:
            row = s.get(StateKV, key)
            return dict(row.value) if row else None

    def _set_kv(self, key: str, value: dict) -> None:
        with self.db.session() as s:
            row = s.get(StateKV, key)
            if row is None:
                s.add(StateKV(key=key, value=value))
            else:
                row.value = value

    def check_account_switch(self, login: int, equity: float, now_utc: datetime | None = None) -> bool:
        """A different MT5 login than last time (e.g. the new 5,000 USD demo) starts a fresh account: the stored
        start, peak and day-start equity are reset, so the drawdown kill switch does not compare a 5,000 account
        with the old 97,000 one. Trades keep their ``account_login``, so the old account's history stays out of
        Jev's memory and the loss-streak cooldown. Returns True when it reset."""
        now_utc = now_utc or datetime.now(UTC)
        known = (self._kv("account") or {}).get("login")
        if known == login:
            return False
        server_day = utc_to_server(now_utc).date().isoformat()
        self._set_kv("account", {"login": login, "since": now_utc.isoformat(), "start_equity": equity,
                                 "previous_login": known})
        self._set_kv("initial_equity", {"value": equity})
        self._set_kv("peak_equity", {"value": equity})
        self._set_kv("day_start", {"date": server_day, "equity": equity})
        log.warning("account_switched", login=login, previous=known, equity=equity)
        return True

    def _account_trades(self):
        """Filter for this account's trades (all trades when the login is not known yet, e.g. in tests)."""
        return Trade.account_login == self.ex.login if self.ex.login is not None else true()

    async def account_state(self, now_utc: datetime) -> AccountState:
        a = await self.ex.gw.call("account_info")
        equity = float(a.equity)
        server_day = utc_to_server(now_utc).date().isoformat()
        day = self._kv("day_start") or {}
        if day.get("date") != server_day:
            day = {"date": server_day, "equity": equity}
            self._set_kv("day_start", day)
            if self.state.paused and (self._kv("paused") or {}).get("reason", "").startswith(DAY_PAUSE_PREFIXES):
                self.state.resume(actor="system")
        peak = max(float((self._kv("peak_equity") or {}).get("value", equity)), equity)
        self._set_kv("peak_equity", {"value": peak})
        initial = self._kv("initial_equity")
        if initial is None:
            initial = {"value": equity}
            self._set_kv("initial_equity", initial)
        day_start_utc = server_to_utc(datetime.fromisoformat(server_day).replace(tzinfo=UTC))
        with self.db.session() as s:
            trades_today = s.scalar(select(func.count()).select_from(Trade).where(Trade.opened_at >= day_start_utc,
                                                                                  self._account_trades()))
            closed = s.scalars(select(Trade).where(Trade.closed_at.is_not(None), self._account_trades())
                               .order_by(Trade.closed_at.desc()).limit(20)).all()
            losses, last_loss = 0, None
            for t in closed:
                if (t.profit or 0) > 0:
                    break
                losses += 1
                last_loss = last_loss or t.closed_at
            # Client loss rules: only trades closed today / this week, and after a manual /resume over them.
            reset = (self._kv(LOSS_RESET_KEY) or {}).get("at")
            reset_utc = datetime.fromisoformat(reset) if reset else None
            week_from = self.week_start_utc(now_utc)
            week_from = max(week_from, reset_utc) if reset_utc else week_from
            day_from = max(day_start_utc, reset_utc) if reset_utc else day_start_utc
            week = s.scalars(select(Trade).where(Trade.closed_at.is_not(None), Trade.closed_at >= week_from,
                                                 self._account_trades()).order_by(Trade.closed_at.desc())).all()
            losses_week = sum(1 for t in week if (t.profit or 0) < 0)
            row_today = 0
            for t in week:
                if _aware(t.closed_at) < day_from or (t.profit or 0) >= 0:
                    break
                row_today += 1
        opens = []
        positions = await self.ex.our_positions()
        by_hand = self._manual_tickets([p.ticket for p in positions])
        for p in positions:
            money = await self.ex.position_risk(p)
            # A position without SL counts as a full-size trade (should never happen: every order has an SL).
            pct = self.s.risk.risk_per_trade_pct if money is None else (money / equity * 100 if equity else 0.0)
            in_profit, drop = await self.ex.position_now(p)
            opens.append(OpenPosition(p.symbol, "buy" if p.type == mt5.POSITION_TYPE_BUY else "sell",
                                      *symbol_currencies(p.symbol), risk_pct=pct, entry=float(p.price_open),
                                      opened_at=datetime.fromtimestamp(p.time, UTC), ticket=p.ticket,
                                      volume=float(p.volume), manual=p.ticket in by_hand, in_profit=in_profit,
                                      drop_pct=drop / equity * 100 if drop is not None and equity else None))
        return AccountState(equity, float(day["equity"]), peak, float(initial["value"]), trades_today or 0, opens,
                            losses, last_loss.replace(tzinfo=None) if last_loss else None,
                            losses_in_row_today=row_today, losses_this_week=losses_week)

    def _manual_tickets(self, tickets: list[int]) -> set[int]:
        """Which of ``tickets`` were placed by hand (dashboard or Telegram)."""
        with self.db.session() as s:
            return set(s.scalars(select(Trade.ticket).where(Trade.ticket.in_(tickets), Trade.source == "manual")).all())

    @staticmethod
    def week_start_utc(now_utc: datetime) -> datetime:
        """Monday 00:00 broker server time of the current week, in UTC."""
        d = utc_to_server(now_utc).date()
        monday = datetime.combine(d - timedelta(days=d.weekday()), time())
        return server_to_utc(monday.replace(tzinfo=UTC))

    async def apply_limit_action(self, lim: LimitCheck, now_utc: datetime) -> None:
        """Pause or halt for a failed account limit, once, with a Telegram alert (kill switch, daily loss, the
        client loss rules)."""
        if lim.action == "kill_switch":
            if not self.state.kill_switch_on:
                self.state.engage_kill_switch(lim.reason, actor="risk")
                await self.notifier.send(f"KILL SWITCH: {lim.reason}. No new trades until you reset it.",
                                         "critical", kind="status_changed",
                                         data={"change": "kill_switch", "reason": lim.reason})
            return
        if self.state.paused or lim.action not in ("pause_until_tomorrow", "pause_until_next_week"):
            return
        if lim.action == "pause_until_next_week":
            until = self.week_start_utc(now_utc) + timedelta(days=7)
            self.state.pause(f"{WEEK_PAUSE_PREFIX} limit: {lim.reason}", actor="risk", until=until)
            await self.notifier.send(
                f"SYSTEM NEEDS IMPROVEMENT: {lim.reason}. No new entries until Monday "
                f"({utc_to_server(until):%d %b} 00:00 server time). Open trades are still managed. Please review "
                "this week's trades; /resume trades again before then.", "warning", kind="status_changed",
                data={"change": "pause", "reason": lim.reason, "rule": "weekly_losses"})
            return
        streak = "losing trades in a row" in lim.reason
        self.state.pause(f"{'loss streak' if streak else 'daily loss limit'}: {lim.reason}", actor="risk")
        await self.notifier.send(f"Paused until tomorrow: {lim.reason}. Open trades are still managed.", "warning",
                                 kind="status_changed", data={"change": "pause", "reason": lim.reason})

    async def check_loss_rules(self, now_utc: datetime | None = None) -> LimitCheck:
        """After trades close: apply the account limits at once (pause and alert) instead of at the next signal."""
        now_utc = now_utc or datetime.now(UTC)
        lim = check_account(await self.account_state(now_utc), self.s.risk)
        if not lim.ok and lim.action != "none":
            await self.apply_limit_action(lim, now_utc)
        return lim

    def reset_loss_rules(self, actor: str, now_utc: datetime | None = None) -> None:
        """A manual /resume over a loss-rule pause: losses closed before now no longer count for the rules."""
        now_utc = now_utc or datetime.now(UTC)
        self._set_kv(LOSS_RESET_KEY, {"at": now_utc.isoformat(), "by": actor})

    def check_limits(self, acct: AccountState, symbol: str, direction: str, entry: float, atr: float,
                     now_utc: datetime | None = None, manual: bool = False):
        """All risk limits for one new entry (also used for approvals and, with ``manual``, trades placed by hand)."""
        now_utc = now_utc or datetime.now(UTC)
        # Cooldown times are compared in naive UTC (trade close times are stored in UTC).
        return check_new_trade(acct, symbol, *symbol_currencies(symbol), self.s.risk, now_utc.replace(tzinfo=None),
                               direction=direction, entry=entry, atr=atr, manual=manual)

    def _streak(self, symbol: str | None = None) -> str:
        """Win / loss streak of this account's closed trades, e.g. W2 or L3."""
        if self.ex.login is not None and symbol is not None:
            return memory_streak([r["r"] for r in load_rows(self.db, self.ex.login, symbol, 20)])
        with self.db.session() as s:
            closed = s.scalars(select(Trade).where(Trade.closed_at.is_not(None)).order_by(Trade.closed_at.desc())
                               .limit(10)).all()
        return memory_streak([(t.profit or 0.0) for t in closed])

    def _strategy_of(self, sig: CandidateSignal) -> str:
        """Which strategy produced ``sig``: crossover, crossover_m5, add_on, test, or the main rule set's name."""
        if sig.context.get("strategy"):
            return sig.context["strategy"]
        if sig.context.get("add_on"):
            return "add_on"
        if sig.context.get("test"):
            return "test"
        return self.s.strategy.rule_set

    def _leg_decided(self, leg_id: str) -> bool:
        since = datetime.now(UTC) - timedelta(days=5)
        with self.db.session() as s:
            rows = s.scalars(select(Signal.snapshot).where(Signal.created_at >= since)).all()
        return any((r or {}).get("leg_id") == leg_id for r in rows)

    def _record(self, sig: CandidateSignal, outcome: str, reason: str, extra: dict | None = None) -> int:
        with self.db.session() as s:
            row = Signal(symbol=sig.symbol, timeframe=sig.timeframe, direction=sig.direction, entry=sig.entry,
                         sl=sig.sl, tp=sig.tp, rule_score=sig.rule_score, reasons=sig.reasons,
                         snapshot={"leg_id": sig.context.get("leg_id"), "checks": sig.checks,
                                   "strategy": self._strategy_of(sig),
                                   "bar_time": sig.bar_time.isoformat(), **(extra or {})},
                         outcome=outcome, outcome_reason=reason)
            s.add(row)
            s.flush()
            return row.id

    async def spec(self, symbol: str) -> SymbolSpec:
        if symbol not in self.specs:
            await self.ex.gw.call("symbol_select", symbol, True)
            self.specs[symbol] = SymbolSpec.from_info(await self.ex.gw.call("symbol_info", symbol))
        return self.specs[symbol]

    # Main entry --------------------------------------------------------------------
    async def on_bar_close(self, symbol: str, now_utc: datetime | None = None) -> Outcome:
        now_utc = now_utc or datetime.now(UTC)
        ok, why = self.state.can_open_new_trades(symbol)
        if not ok:
            return Outcome(symbol, "skipped", why)
        server_now = utc_to_server(now_utc)
        block = session_block(server_now, self.s.risk.session)
        if block:
            return Outcome(symbol, "skipped", block)

        etf, ttf = self.s.timeframes.entry, self.s.timeframes.trend
        entry = add_indicators(await self.md.bars(symbol, etf, BARS), self.s.strategy)
        trend = add_indicators(await self.md.bars(symbol, ttf, BARS), self.s.strategy)
        trend = closed_trend_bars(trend, entry.index[-1], etf, ttf)
        res = filters.apply_result(self.evaluate(symbol, trend, entry, etf), trend, entry, self.s.strategy)
        if res.signal is None:
            addon = await self.addon_candidate(symbol, trend, entry)
            if addon is None:
                return Outcome(symbol, "no_signal", res.reject_reason or "")
            why = filters.apply(addon, trend, entry, self.s.strategy)
            if why:
                return Outcome(symbol, "no_signal", f"{res.reject_reason or ''}; add-on: {why}")
            res.signal = addon
        sig = res.signal
        if self._leg_decided(sig.context.get("leg_id", "")):
            return Outcome(symbol, "no_signal", "same setup already decided")
        return await self._process(sig, entry, now_utc)

    async def addon_candidate(self, symbol: str, trend, entry) -> CandidateSignal | None:
        """A same-direction add-on trade in a strong trend (AFS, 18 Nov meeting): only when every open position on
        the symbol is already safe (stop at breakeven or better, so its risk is 0), the trend TF still points the
        trade's way, and the spacing rule allows a new entry. The candidate then goes through every normal step,
        and the Jev gate decides whether to take it and how big. At most one evaluation per H1 hour."""
        cfg = self.s.trade_management.add_ons
        if not cfg.enabled or not self.s.ai.jev_enabled or self.jev is None:
            return None
        positions = [p for p in await self.ex.our_positions() if p.symbol == symbol]
        if not positions:
            return None
        direction = "buy" if positions[0].type == mt5.POSITION_TYPE_BUY else "sell"
        if any(("buy" if p.type == mt5.POSITION_TYPE_BUY else "sell") != direction for p in positions):
            return None
        for p in positions:
            risk = await self.ex.position_risk(p)
            if risk is None or risk > 0:
                return None  # a position still at risk: no add-on yet
        if trend_direction(trend) != ("up" if direction == "buy" else "down"):
            return None
        last = entry.iloc[-1]
        atr = float(last["atr"])
        if not atr:
            return None
        tick = await self.ex.gw.call("symbol_info_tick", symbol)
        if tick is None:
            return None
        price = tick.ask if direction == "buy" else tick.bid
        sign = 1 if direction == "buy" else -1
        newest = max(positions, key=lambda p: p.time)
        hour = entry.index[-1].floor("h")
        leg = f"addon-{newest.ticket}-{hour:%Y%m%d%H}"
        if self._leg_decided(leg):
            return None
        sl = price - sign * cfg.sl_atr * atr
        tp = price + sign * cfg.sl_atr * atr * cfg.tp_r
        return CandidateSignal(symbol=symbol, timeframe=self.s.timeframes.entry, direction=direction,  # type: ignore[arg-type]
                               bar_time=entry.index[-1], entry=price, sl=sl, tp=tp, atr=atr, rule_score=1.0,
                               reasons=[f"Add-on {direction}: {len(positions)} open {direction} trade(s) already "
                                        "safe at breakeven or better, trend still with us",
                                        f"SL {cfg.sl_atr} ATR, TP {cfg.tp_r}R"],
                               checks={"direction": direction, "add_on": True},
                               context={"leg_id": leg, "add_on": True, "opposing_sr": None,
                                        "support_line": None, "resistance_line": None})

    async def on_bar_close_crossover(self, symbol: str, now_utc: datetime | None = None,
                                     name: str = "crossover") -> Outcome:
        """A crossover strategy (``strategy.crossover`` or ``strategy.crossover_m5``), run at each close of its entry
        bar. Same steps as a main signal after the rules: limits, verification, news, Jev, sizing, mode."""
        cx = self.s.strategy.crossovers[name]
        now_utc = now_utc or datetime.now(UTC)
        if not cx.enabled:
            return Outcome(symbol, "no_signal", f"{name}: off")
        ok, why = self.state.can_open_new_trades(symbol)
        if not ok:
            return Outcome(symbol, "skipped", why)
        block = session_block(utc_to_server(now_utc), self.s.risk.session)
        if block:
            return Outcome(symbol, "skipped", block)
        entry = s5_columns(add_indicators(await self.md.bars(symbol, cx.entry, BARS), self.s.strategy))
        trend = add_indicators(await self.md.bars(symbol, cx.trend, BARS), self.s.strategy)
        trend = closed_trend_bars(trend, entry.index[-1], cx.entry, cx.trend)
        prm = S5Params("cross", trend="trend" if cx.trend_filter else "none", sl_atr=cx.sl_atr, tp_r=cx.tp_r,
                       pair=cx.pair)
        if self.s.strategy.retest.enabled:
            res = crossover_retest_evaluate(symbol, trend, entry, self.s.strategy, cx.entry, prm)
        else:
            res = s5_evaluate(symbol, trend, entry, self.s.strategy, cx.entry, prm)
        if cx.filters:
            res = filters.apply_result(res, trend, entry, self.s.strategy)
        if res.signal is None:
            return Outcome(symbol, "no_signal", f"{name}: {res.reject_reason or ''}")
        sig = res.signal
        if not cx.one_per_day:
            sig.context["leg_id"] = cross_bar_leg(symbol, name, sig.context.get("cross_bar") or sig.bar_time,
                                                  "up" if sig.direction == "buy" else "down")
        if self._leg_decided(sig.context.get("leg_id", "")):
            return Outcome(symbol, "no_signal", f"{name}: same setup already decided")
        sig.context["strategy"] = name
        sig.reasons.insert(0, f"Crossover ({cx.entry}/{cx.trend}): EMA/SMA {cx.pair}"
                              + (" at the retest" if sig.context.get("retest") else ""))
        return await self._process(sig, entry, now_utc)

    async def on_bar_close_setup(self, symbol: str, kind: str, now_utc: datetime | None = None) -> Outcome:
        """One price-action setup of ``strategy.setups`` (smc, zone, tline, emafib), run at each close of its entry
        bar. Same steps as a main signal after the rules: limits, verification, news, Jev, sizing, mode."""
        cfg = self.s.strategy.setups.get(kind)
        now_utc = now_utc or datetime.now(UTC)
        if cfg is None or not cfg.enabled:
            return Outcome(symbol, "no_signal", f"{kind}: off")
        ok, why = self.state.can_open_new_trades(symbol)
        if not ok:
            return Outcome(symbol, "skipped", why)
        block = session_block(utc_to_server(now_utc), self.s.risk.session)
        if block:
            return Outcome(symbol, "skipped", block)
        st = self.s.strategy
        entry = add_indicators(await self.md.bars(symbol, cfg.entry, BARS), st)
        trend = add_indicators(await self.md.bars(symbol, cfg.trend, BARS), st)
        trend = closed_trend_bars(trend, entry.index[-1], cfg.entry, cfg.trend)
        res = setup_evaluate(symbol, trend, entry, st, cfg.entry, setup_params(kind, cfg))
        if cfg.filters:
            res = filters.apply_result(res, trend, entry, st)
        if res.signal is None:
            reason = res.reject_reason or ""
            return Outcome(symbol, "no_signal", reason if reason.startswith(f"{kind}:") else f"{kind}: {reason}")
        sig = res.signal
        if self._leg_decided(sig.context.get("leg_id", "")):
            return Outcome(symbol, "no_signal", f"{kind}: same setup already decided")
        sig.context["strategy"] = kind
        sig.reasons[0] = f"{SETUP_NAMES[kind]} ({cfg.entry}/{cfg.trend})"
        return await self._process(sig, entry, now_utc)

    def _own_risk_pct(self, sig: CandidateSignal) -> float | None:
        """A strategy's own base risk per trade (crossover or a setup), None = risk.risk_per_trade_pct."""
        name = self._strategy_of(sig)
        if name in self.s.strategy.crossovers:
            return self.s.strategy.crossovers[name].risk_pct
        cfg = self.s.strategy.setups.get(name)
        return cfg.risk_pct if cfg is not None else None

    async def on_bar_close_daily_min(self, symbol: str, now_utc: datetime | None = None) -> Outcome:
        """Daily minimum trade (``strategy.daily_min``), run at each entry-bar close after the other strategies.
        Nothing opened yet this server day and the clock is inside the window: a small trend trade (H1 EMA direction,
        market entry, ATR stop). Every safety step of ``_process`` still applies; a critical blocker (pause, loss
        rules, news blackout, wide spread, margin, Jev rating the news risk high) skips this bar, and the next bar
        tries again until the cutoff, when one Telegram note says why the day stayed empty."""
        dm = self.s.strategy.daily_min
        now_utc = now_utc or datetime.now(UTC)
        if not dm.enabled:
            return Outcome(symbol, "no_signal", "daily minimum trade off")
        server_day = utc_to_server(now_utc).date().isoformat()
        if now_utc.hour < dm.after_utc_hour:
            return Outcome(symbol, "no_signal", f"daily minimum trade: starts at {dm.after_utc_hour:02d}:00 UTC")
        if now_utc.hour >= dm.until_utc_hour:
            await self._daily_min_report(server_day, now_utc)
            return Outcome(symbol, "no_signal", f"daily minimum trade: past {dm.until_utc_hour:02d}:00 UTC")
        acct = await self.account_state(now_utc)
        if acct.trades_today > 0:
            return Outcome(symbol, "no_signal", f"daily minimum trade: already {acct.trades_today} trade(s) today")
        out = await self._daily_min_try(symbol, now_utc)
        if out.status in ("skipped", "no_signal", "failed"):
            self._dm_blocked[server_day] = out.reason
        return out

    async def _daily_min_try(self, symbol: str, now_utc: datetime) -> Outcome:
        dm = self.s.strategy.daily_min
        ok, why = self.state.can_open_new_trades(symbol)
        if not ok:
            return Outcome(symbol, "skipped", f"{why} ({self.state.paused_reason})" if why == "paused" else why)
        block = session_block(utc_to_server(now_utc), self.s.risk.session)
        if block:
            return Outcome(symbol, "skipped", block)
        etf, ttf = self.s.timeframes.entry, self.s.timeframes.trend
        entry = add_indicators(await self.md.bars(symbol, etf, BARS), self.s.strategy)
        trend = add_indicators(await self.md.bars(symbol, ttf, BARS), self.s.strategy)
        trend = closed_trend_bars(trend, entry.index[-1], etf, ttf)
        t, last = trend.iloc[-1], entry.iloc[-1]
        close, fast, slow, ema_t, atr = (float(x) for x in (t["close"], t["ema_fast"], t["ema_slow"],
                                                            t["ema_trend"], last["atr"]))
        if any(math.isnan(x) for x in (close, fast, slow, ema_t, atr)) or atr <= 0:
            return Outcome(symbol, "no_signal", "daily minimum trade: indicators not ready")
        direction = "buy" if fast > slow else "sell" if fast < slow else ("buy" if close > ema_t else "sell")
        sign = 1 if direction == "buy" else -1
        aligned = (close - ema_t) * sign > 0
        tick = await self.ex.gw.call("symbol_info_tick", symbol)
        if tick is None:
            return Outcome(symbol, "skipped", f"no price for {symbol}")
        price = tick.ask if direction == "buy" else tick.bid
        tp_r = max(dm.tp_r, self.s.risk.min_reward_risk * 1.0001)  # never below the minimum reward:risk
        risk_dist = dm.sl_atr * atr
        reasons = [f"Daily minimum trade: no trade opened yet today, small {direction} with the H1 trend "
                   f"(EMA{self.s.strategy.ema.fast} {'above' if sign > 0 else 'below'} EMA{self.s.strategy.ema.slow})",
                   f"SL {dm.sl_atr} ATR, TP {tp_r:.2f}R, risk {dm.risk_pct}%"]
        if not aligned:
            reasons.append(f"H1 close is on the other side of EMA{self.s.strategy.ema.trend}: half size")
        sig = CandidateSignal(symbol=symbol, timeframe=etf, direction=direction,  # type: ignore[arg-type]
                              bar_time=entry.index[-1], entry=price, sl=price - sign * risk_dist,
                              tp=price + sign * risk_dist * tp_r, atr=atr, rule_score=0.4, reasons=reasons,
                              checks={"direction": direction, "daily_min": True},
                              context={"leg_id": f"dailymin-{entry.index[-1]:%Y%m%d%H%M}", "strategy": "daily_min",
                                       "daily_min": True, "size_factor": 1.0 if aligned else 0.5,
                                       "opposing_sr": None, "support_line": None, "resistance_line": None})
        return await self._process(sig, entry, now_utc, daily_min=True)

    async def _daily_min_report(self, server_day: str, now_utc: datetime) -> None:
        """Once per server day, after the cutoff: note why no trade opened today (dashboard and log, not Telegram)."""
        key = "daily_min_report"
        if (self._kv(key) or {}).get("date") == server_day:
            return
        self._set_kv(key, {"date": server_day})
        acct = await self.account_state(now_utc)
        if acct.trades_today > 0:
            return
        why = self._dm_blocked.get(server_day) or "no reason recorded (the bot may have started late today)"
        await self.notifier.send(f"No trade opened today ({server_day}). The daily minimum trade was skipped: {why}",
                                 "warning", kind="info",
                                 data=no_telegram({"daily_min": "skipped", "reason": why}))

    def evaluate(self, symbol: str, trend, entry, etf: str):
        """Run the configured rule set (``strategy.rule_set``) on the closed bars."""
        st = self.s.strategy
        if st.rule_set == "london":
            lc = st.london
            fn = london_retest_evaluate if st.retest.enabled else london_evaluate
            return fn(symbol, trend, london_columns(entry), st, etf,
                      params=LondonParams(lc.trend, lc.sl, lc.tp_r, lc.end_hour))
        return evaluate(symbol, trend, entry, st, etf)

    async def test_signal(self, symbol: str, direction: str, now_utc: datetime | None = None,
                          skip_ai: bool = False) -> Outcome:
        """DEMO ONLY, for understanding the flow: a forced signal (not from the strategy) that goes through
        exactly the same steps as a real one: limits, verification, news, sentiment, Jev, sizing and the
        current mode (paper / approval card / auto order). SL and TP are set like a manual trade.
        ``skip_ai`` bypasses only the Jev gate (a forced signal has no strategy score, so Jev rejects it);
        every other check still runs. Real signals never skip Jev."""
        from fxbot.control.manual import manual_levels

        now_utc = now_utc or datetime.now(UTC)
        a = await self.ex.gw.call("account_info")
        if a is None or a.trade_mode != mt5.ACCOUNT_TRADE_MODE_DEMO:
            return Outcome(symbol, "skipped", "test signals are allowed on a DEMO account only")
        ok, why = self.state.can_open_new_trades(symbol)
        if not ok:
            return Outcome(symbol, "skipped", why)
        raw = await self.md.bars(symbol, self.s.timeframes.entry, BARS)
        entry = add_indicators(raw, self.s.strategy)
        tick = await self.ex.gw.call("symbol_info_tick", symbol)
        if tick is None:
            return Outcome(symbol, "skipped", f"no price for {symbol}")
        price = tick.ask if direction == "buy" else tick.bid
        plan = manual_levels(raw, direction, price, self.s)  # adds its own indicators
        if plan is None:
            return Outcome(symbol, "skipped", "could not compute SL/TP (ATR not ready)")
        sig = CandidateSignal(symbol=symbol, timeframe=self.s.timeframes.entry, direction=direction,  # type: ignore[arg-type]
                              bar_time=entry.index[-1], entry=price, sl=plan.sl, tp=plan.tp, atr=plan.atr,
                              rule_score=0.0, reasons=["TEST signal: forced from Telegram, not from the strategy"],
                              context={"leg_id": f"test-{uuid.uuid4().hex[:8]}", "test": True})
        if skip_ai:
            sig.reasons.append("Jev AI gate bypassed for this test (noai)")
        return await self._process(sig, entry, now_utc, skip_ai=skip_ai)

    async def _process(self, sig: CandidateSignal, entry, now_utc: datetime, skip_ai: bool = False,
                       daily_min: bool = False) -> Outcome:
        """Steps after a signal exists: limits, verification, news/sentiment, Jev, sizing, then the mode.
        ``daily_min``: the daily minimum trade. Jev may shrink it but only a high news risk rejects it, and a Jev
        outage does not stop it (see ``on_bar_close_daily_min``)."""
        symbol = sig.symbol
        acct = await self.account_state(now_utc)
        lim = self.check_limits(acct, symbol, sig.direction, sig.entry, sig.atr, now_utc)
        if not lim.ok:
            await self.apply_limit_action(lim, now_utc)
            sid = self._record(sig, "skipped", f"limit: {lim.reason}")
            return Outcome(symbol, "skipped", lim.reason, sid)

        spec = await self.spec(symbol)
        tick = await self.ex.gw.call("symbol_info_tick", symbol)
        spread_pts = (tick.ask - tick.bid) / spec.point if tick else 999
        blocker = self.news.calendar.blocker_at(now_utc) if self.news else None
        ver = verify(sig, spec, self.s.risk, spread_pts, blocker, min_sl_price=self.s.strategy.min_sl_price)
        # Stage details stored with the signal row (the dashboard's Signals page shows them).
        ctx: dict = {"verification": {"passed": ver.passed, "failures": list(ver.failures)}}
        if not ver.passed:
            sid = self._record(sig, "skipped", "; ".join(ver.failures), ctx)
            return Outcome(symbol, "skipped", "; ".join(ver.failures), sid)

        scores = self.news.usable_sentiment() if self.news else {}
        if self.s.ai.sentiment_enabled:
            sent = sentiment_filter(symbol, sig.direction, scores, self.s.news.sentiment)
        else:
            sent = SentimentDecision(1.0, None, "sentiment filter off (ai.sentiment_enabled)")
        ctx["sentiment_detail"] = {"text": sent.reason, "factor": sent.factor, **scores}
        if sent.factor == 0:
            sid = self._record(sig, "skipped", sent.reason, ctx)
            return Outcome(symbol, "skipped", sent.reason, sid)

        verdict, gate_text, outage = None, "Jev not configured", self.jev is None
        if skip_ai:  # demo test signals only (see test_signal)
            gate_text, outage = "Jev bypassed (TEST, noai)", False
        elif not self.s.ai.jev_enabled:
            gate_text, outage = "Jev off (ai.jev_enabled)", False
        elif self.jev is not None:
            nxt = self.news.calendar.next_event(symbol, now_utc) if self.news else None
            mins = int((nxt.time - now_utc).total_seconds() // 60) if nxt else None
            atr_med = float(entry["atr"].iloc[-100:].median())
            snap = build_snapshot(sig, spread_pts, atr_med, mins, scores or None, self._streak(symbol),
                                  extra=await self._gold_context(sig, entry, now_utc, scores))
            ctx["entry_context"] = {"session": snap.get("session"), "kind": self._strategy_of(sig)}
            try:
                verdict = await self.jev.evaluate(snap, session_id=f"live-{symbol}")
                ctx["jev_verdict_id"] = self._log_jev(verdict, snap)
                ctx["entry_context"]["jev_decision"] = verdict.decision
                gate_text = jev_text(verdict)
            except JevError as e:
                outage, gate_text = True, f"AI unavailable ({str(e)[:80]})"
                ctx["jev_verdict_id"] = self._log_jev(None, snap, error=str(e))
        if daily_min:
            outage = False  # an unreachable Jev is not a critical blocker: the minimum trade goes on at its own size
        if outage and self.s.ai.on_outage == "skip" and self.s.mode != "paper":
            sid = self._record(sig, "skipped", f"AI unavailable: {gate_text}", {**ctx, "jev": gate_text})
            return Outcome(symbol, "skipped", f"AI unavailable ({gate_text})", sid)
        overruled = False
        if daily_min and verdict is not None and verdict.action == "skip" and verdict.news_risk != "high":
            overruled = True  # not severe: the minimum trade still goes, at half size
            gate_text += " | daily minimum trade: Jev's skip overruled, half size"
        elif verdict is not None and verdict.action == "skip":
            sid = self._record(sig, "skipped", f"Jev skip: {verdict.reason}. {gate_text}", {**ctx, "jev": gate_text})
            return Outcome(symbol, "skipped", f"{verdict.reason}. {gate_text}", sid)

        jev_factor = (risk_factor(verdict, self.s.risk.risk_per_trade_pct, self.s.ai.max_risk_pct)
                      if verdict is not None else 1.0)
        if daily_min:  # small by design: Jev can only shrink it, and it has its own base risk
            jev_factor = 0.5 if overruled else min(1.0, jev_factor)
            jev_factor *= sig.context.get("size_factor", 1.0)
            jev_factor *= self.s.strategy.daily_min.risk_pct / self.s.risk.risk_per_trade_pct
        own_risk = self._own_risk_pct(sig)
        if own_risk and self.s.risk.risk_per_trade_pct:
            jev_factor *= own_risk / self.s.risk.risk_per_trade_pct  # the strategy's own base risk
        # Sentiment against the trade caps the size (and cancels any raise); otherwise Jev's factor applies.
        factor = jev_factor if sent.factor >= 1 else min(sent.factor, jev_factor)
        if factor > 1:
            gate_text += f" | risk {self.s.risk.risk_per_trade_pct * factor:.2f}% (strong setup)"
        est_entry = tick.ask if sig.direction == "buy" else tick.bid
        budget = remaining_risk_pct(acct, self.s.risk)
        lots_left = bot_lots_left(acct, self.s.risk)
        size = await self.ex.size(symbol, sig.direction, est_entry, sig.sl, spec, acct.equity, factor, budget,
                                  lots_left=lots_left)
        if size.lots <= 0:
            sid = self._record(sig, "skipped", size.reason, {**ctx, "jev": gate_text})
            return Outcome(symbol, "skipped", size.reason, sid)
        margin = await self.ex.margin_check(symbol, sig.direction, size.lots, est_entry)
        if not margin.ok:
            sid = self._record(sig, "skipped", f"margin: {margin.reason}", {**ctx, "jev": gate_text})
            return Outcome(symbol, "skipped", f"margin: {margin.reason}", sid)

        extra = {**ctx, "jev": gate_text, "sentiment": sent.reason, "factor": factor, "lots": size.lots,
                 "risk": size.risk_amount, "open_risk_budget_pct": round(budget, 3),
                 "risk_pct": round(size.risk_amount / acct.equity * 100, 2) if acct.equity else None}
        if self.s.mode == "paper":
            sid = self._record(sig, "paper", f"paper trade {size.lots} lots", extra)
            await self.notifier.send(self._signal_text("PAPER", sig, size.lots, size.risk_amount, gate_text,
                                                       sent.reason), kind="info",
                                     data={"paper": True, "symbol": symbol, "direction": sig.direction,
                                           "lots": size.lots, "signal_id": sid})
            return Outcome(symbol, "paper", "paper mode", sid, details=extra)
        if self.s.mode == "semi_auto" or outage:
            sid = self._record(sig, "pending", "waiting for approval", extra)
            full = await self.ex.size(symbol, sig.direction, est_entry, sig.sl, spec, acct.equity, 1.0, budget,
                                      lots_left=lots_left)
            card = ApprovalCard(uuid.uuid4().hex[:8], symbol, sig.direction, est_entry, sig.sl, sig.tp, full.lots,
                                full.risk_amount, sig.reward_risk, sig.reasons, gate_text,
                                now_utc + timedelta(minutes=self.s.telegram.approval_timeout_minutes), factor,
                                [sent.reason])
            self.approvals[card.id] = PendingApproval(card, sig, spec, sid)
            await self.notifier.approval(card)
            return Outcome(symbol, "approval", gate_text, sid, details={"approval_id": card.id})
        return await self._open(sig, spec, size.lots, size.risk_amount, extra, gate_text, sent.reason,
                                source="auto")

    async def _open(self, sig: CandidateSignal, spec: SymbolSpec, lots: float, risk: float, extra: dict,
                    gate_text: str, sent_text: str, source: str, signal_id: int | None = None) -> Outcome:
        strategy = self._strategy_of(sig)
        res = await self.ex.open_market(sig.symbol, sig.direction, lots, sig.sl, sig.tp, spec,
                                        comment=f"fxbot {strategy}")
        if signal_id is None:
            signal_id = self._record(sig, "traded" if res.ok else "failed", res.message, extra)
        else:
            with self.db.session() as s:
                row = s.get(Signal, signal_id)
                row.outcome, row.outcome_reason = ("traded" if res.ok else "failed"), res.message
        if not res.ok:
            await self.notifier.send(f"Order FAILED {sig.symbol} {sig.direction}: {res.message}", "error",
                                     data={"symbol": sig.symbol, "signal_id": signal_id, "error": res.message})
            return Outcome(sig.symbol, "failed", res.message, signal_id)
        with self.db.session() as s:
            s.add(Trade(signal_id=signal_id, ticket=res.ticket, symbol=sig.symbol, direction=sig.direction,
                        volume=res.volume or lots, entry_price=res.price or sig.entry, sl=sig.sl, tp=sig.tp,
                        initial_risk=risk, source=source, sl_history=[], account_login=self.ex.login,
                        strategy=strategy))
        await self.notifier.send(self._signal_text("OPENED", sig, res.volume or lots, risk, gate_text, sent_text,
                                                   price=res.price, strategy=strategy), kind="trade_opened",
                                 data={"ticket": res.ticket, "symbol": sig.symbol, "direction": sig.direction,
                                       "lots": res.volume or lots, "price": res.price or sig.entry, "sl": sig.sl,
                                       "tp": sig.tp, "risk": risk, "signal_id": signal_id, "source": source})
        return Outcome(sig.symbol, "opened", "ok", signal_id, res.ticket)

    async def resolve_approval(self, approval_id: str, approve: bool, factor: float | None = None,
                               actor: str = "telegram", now: datetime | None = None) -> Outcome | None:
        pa = self.approvals.pop(approval_id, None)
        if pa is None:
            return None
        sig = pa.signal
        now = now or datetime.now(UTC)
        if not approve:
            self._mark(pa.signal_id, "skipped", f"rejected by {actor}")
            return Outcome(sig.symbol, "skipped", "rejected", pa.signal_id)
        if now > pa.card.expires_at:
            self._mark(pa.signal_id, "skipped", "approval expired")
            return Outcome(sig.symbol, "skipped", "approval expired", pa.signal_id)
        ok, why = self.state.can_open_new_trades(sig.symbol)
        if not ok:
            self._mark(pa.signal_id, "skipped", why)
            return Outcome(sig.symbol, "skipped", why, pa.signal_id)
        tick = await self.ex.gw.call("symbol_info_tick", sig.symbol)
        price = tick.ask if sig.direction == "buy" else tick.bid
        # Price must still be on the right side of SL/TP with at least half the original reward left.
        if (price - sig.sl) * sig.sign <= 0 or (sig.tp - price) * sig.sign < 0.5 * sig.reward_distance:
            self._mark(pa.signal_id, "skipped", "price moved too far before approval")
            return Outcome(sig.symbol, "skipped", "price moved too far", pa.signal_id)
        acct = await self.account_state(now)
        # Other trades may have opened while the card waited: re-check the limits and the open-risk budget.
        lim = self.check_limits(acct, sig.symbol, sig.direction, price, sig.atr, now)
        if not lim.ok:
            self._mark(pa.signal_id, "skipped", f"limit: {lim.reason}")
            return Outcome(sig.symbol, "skipped", lim.reason, pa.signal_id)
        size = await self.ex.size(sig.symbol, sig.direction, price, sig.sl, pa.spec, acct.equity,
                                  factor if factor is not None else pa.card.suggested_factor,
                                  remaining_risk_pct(acct, self.s.risk), lots_left=bot_lots_left(acct, self.s.risk))
        if size.lots <= 0:
            self._mark(pa.signal_id, "skipped", size.reason)
            return Outcome(sig.symbol, "skipped", size.reason, pa.signal_id)
        return await self._open(sig, pa.spec, size.lots, size.risk_amount, {}, pa.card.gate_summary, "",
                                source="approved", signal_id=pa.signal_id)

    def expire_approvals(self, now: datetime | None = None) -> list[str]:
        now = now or datetime.now(UTC)
        gone = [k for k, v in self.approvals.items() if now > v.card.expires_at]
        for k in gone:
            self._mark(self.approvals.pop(k).signal_id, "skipped", "approval expired")
        return gone

    async def _gold_context(self, sig: CandidateSignal, entry, now_utc: datetime, scores: dict) -> dict:
        """Session, daily-open distance, daily ATR regime, next USD event and XAU / USD sentiment for Jev."""
        try:
            daily = await self.md.bars(sig.symbol, "D1", 60)
        except Exception as e:  # context only: Jev still gets the core snapshot
            log.debug("daily_bars_unavailable", symbol=sig.symbol, error=str(e)[:120])
            daily = None
        usd = self.news.calendar.next_high_impact("USD", now_utc) if self.news else None
        mins = int((usd.time - now_utc).total_seconds() // 60) if usd else None
        ctx = gold_context(sig, now_utc, entry, daily, mins, scores, self.s.strategy.atr_period)
        ctx.update(await self.market_context(sig.symbol, now_utc))
        ctx["past_trades"] = trade_memory(self.db, self.ex.login, sig.symbol, self.s.ai.memory, sig.direction,
                                          trading_session(now_utc))
        return ctx

    async def market_context(self, symbol: str, now_utc: datetime) -> dict:
        """What a trader glances at before any decision: the H4 and trend-TF picture and the Forex Factory
        calendar. Used for entries and for managing open trades."""
        out: dict = {}
        for tf in ("H4", self.s.timeframes.trend):
            try:
                df = add_indicators(await self.md.bars(symbol, tf, 300), self.s.strategy)
                out[f"{tf}_trend"] = tf_trend(df)
            except Exception as e:  # context only
                log.debug("trend_context_unavailable", symbol=symbol, tf=tf, error=str(e)[:120])
        if self.news:
            out["forex_factory"] = self.news.calendar.events_view(symbol, now_utc)
        return out

    def memory_for(self, symbol: str) -> dict:
        """This account's trade memory for managing open trades (no direction filter)."""
        return summarize(load_rows(self.db, self.ex.login, symbol, self.s.ai.memory.lookback_trades),
                         last_n=self.s.ai.memory.last_n) if self.s.ai.memory.enabled else {}

    def _mark(self, signal_id: int, outcome: str, reason: str) -> None:
        with self.db.session() as s:
            row = s.get(Signal, signal_id)
            if row:
                row.outcome, row.outcome_reason = outcome, reason

    def _log_jev(self, v: GateVerdict | None, snap: dict, error: str | None = None) -> int:
        """Store the Jev call; returns the row id (kept with the signal row as ``jev_verdict_id``)."""
        with self.db.session() as s:
            row = AiVerdict(kind="jev_gate", model=v.result.served_model if v else self.jev.client.model,
                            request=snap, response=v.result.raw if v else {}, ok=v is not None, error=error,
                            latency_ms=v.result.latency_ms if v else None, cost_usd=v.result.cost_usd if v else None)
            s.add(row)
            s.flush()
            return row.id

    @staticmethod
    def _signal_text(tag: str, sig: CandidateSignal, lots: float, risk: float, gate: str, sent: str,
                     price: float | None = None, strategy: str | None = None) -> str:
        reasons = "\n".join(f"  - {r}" for r in sig.reasons[:6])
        return (f"{tag} {sig.symbol} {sig.direction.upper()} {lots} lots @ {price or sig.entry:.5g}\n"
                + (f"Strategy: {strategy}\n" if strategy else "")
                + f"SL {sig.sl:.5g}  TP {sig.tp:.5g}  R:R {sig.reward_risk:.2f}  risk ${risk:,.0f}\n"
                f"{gate}\n{sent}\n{reasons}")


__all__ = ["Pipeline", "Outcome", "MAGIC"]
