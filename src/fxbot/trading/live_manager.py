"""Live open-position manager: same decisions as the backtester (trading.management), applied via MT5.

Broker-side SL/TP do the intrabar exits. At each entry-timeframe bar close this module applies
partial profit booking / breakeven / trailing / time exit / Supertrend-flip exit, then lets Jev review each open
trade like a human trader (``ai.jev_manage``: hold, tighten, book half, close; it can only take risk off), and
records positions the broker closed. Before a high-impact news event it moves profitable trades to breakeven.

Every ticket is handled on its own (gold may hold up to N positions on one symbol): its own DB row, initial SL,
breakeven flag, open time and close sync. ``reconcile`` adds a DB row for any bot position the DB does not know
(for example after a crash between order send and DB write), so it is managed and synced like the others.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import MetaTrader5 as mt5
from sqlalchemy import select

from fxbot.ai.jev import JevError
from fxbot.ai.jev_manage import JevManager, ManageAnswer, answer_text
from fxbot.ai.snapshot import trading_session
from fxbot.config import Settings
from fxbot.core.notifier import Notifier
from fxbot.indicators import add_indicators
from fxbot.logging_setup import get_logger
from fxbot.mt5.market_data import MarketData, SymbolSpec
from fxbot.storage.db import Database
from fxbot.storage.models import AiVerdict, Trade
from fxbot.timeutil import server_to_utc
from fxbot.trading.executor import Executor
from fxbot.trading.management import SAFE_SL_REASONS, Bar, Position, on_bar_close, partial_volume

log = get_logger(__name__)

DEAL_REASONS = {
    mt5.DEAL_REASON_SL: "sl", mt5.DEAL_REASON_TP: "tp", mt5.DEAL_REASON_SO: "stop_out",
    mt5.DEAL_REASON_CLIENT: "manual", mt5.DEAL_REASON_MOBILE: "manual", mt5.DEAL_REASON_WEB: "manual",
    mt5.DEAL_REASON_EXPERT: "system",
}


def _aware(dt: datetime | None) -> datetime | None:
    return None if dt is None else (dt if dt.tzinfo else dt.replace(tzinfo=UTC))


class LiveManager:
    def __init__(self, settings: Settings, db: Database, md: MarketData, ex: Executor, notifier: Notifier,
                 spec_lookup, jev: JevManager | None = None, context=None):
        self.s = settings
        self.db = db
        self.md = md
        self.ex = ex
        self.notifier = notifier
        self.spec_lookup = spec_lookup  # async (symbol) -> SymbolSpec
        self.jev = jev  # Jev trade manager (None = rules only)
        self.context = context  # the Pipeline: market_context(), memory_for(), news, for Jev's state
        self.protected: set[str] = set()  # news events whose pre-event protection already ran

    def _own_management(self, strategy: str | None) -> tuple[str, float] | None:
        """(entry TF, time limit in hours) for a strategy managed on its own bars: a crossover, or a setup whose
        entry TF or time limit differs from the main ones. None = the main entry TF and trade_management."""
        cx = self.s.strategy.crossovers.get(strategy or "")
        if cx is not None:
            return cx.entry, cx.max_hours
        cfg = self.s.strategy.setups.get(strategy or "")
        if cfg is None or (cfg.entry == self.s.timeframes.entry and cfg.max_hours is None):
            return None
        return cfg.entry, cfg.max_hours or self.s.trade_management.max_trade_duration_hours

    async def manage_symbol(self, symbol: str, now_utc: datetime | None = None,
                            strategy: str | None = None) -> list[str]:
        """Run at an entry-timeframe bar close for ``symbol``. Returns a list of actions taken. ``strategy``: only
        that strategy's trades, at the close of its own faster bar (M5) between two main bars, rules only: Jev
        reviews every trade at the main bar close."""
        now_utc = now_utc or datetime.now(UTC)
        actions = []
        positions = [p for p in await self.ex.our_positions() if p.symbol == symbol]
        if positions and strategy is not None:
            with self.db.session() as s:
                mine = set(s.scalars(select(Trade.ticket).where(Trade.strategy == strategy,
                                                                Trade.closed_at.is_(None))).all())
            positions = [p for p in positions if p.ticket in mine]
        if not positions:
            return actions
        spec: SymbolSpec = await self.spec_lookup(symbol)
        df = add_indicators(await self.md.bars(symbol, self.s.timeframes.entry, 300), self.s.strategy)
        last = df.iloc[-1]
        tick = await self.ex.gw.call("symbol_info_tick", symbol)
        spread = (tick.ask - tick.bid) if tick else 0.0
        bar = Bar(df.index[-1].to_pydatetime(), float(last["open"]), float(last["high"]), float(last["low"]),
                  float(last["close"]), spread, int(last["st_dir"]), float(last["atr"]))
        review: dict[int, tuple] = {}  # ticket -> (MT5 position, Position, direction) left for Jev
        own: dict[str, tuple[Bar, object]] = {}  # entry TF + time limit -> (bar, management config)
        for p in positions:
            direction = "buy" if p.type == mt5.POSITION_TYPE_BUY else "sell"
            with self.db.session() as s:
                t = s.scalar(select(Trade).where(Trade.ticket == p.ticket))
                own_tf = self._own_management(t.strategy if t else None)
                initial_sl = t.sl if t else p.sl
                be_done = bool(t and any(h.get("reason") in SAFE_SL_REASONS for h in (t.sl_history or [])))
                opened = _aware(t.opened_at) if t else server_to_utc(datetime.fromtimestamp(p.time, UTC))
                partial_done = bool(t and p.volume < (t.volume or 0) - 1e-9)  # MT5 keeps the ticket, volume shrinks
            pos = Position(symbol, direction, p.price_open, p.sl, p.tp, p.volume, opened, 0.0,
                           initial_sl=initial_sl, breakeven_done=be_done or partial_done, partial_done=partial_done)
            be_buffer = spread + 2 * spec.point
            p_bar, p_cfg = bar, self.s.trade_management
            if own_tf is not None:  # crossover / a setup: managed on its own bars and time limit, as backtested
                key = f"{own_tf[0]}:{own_tf[1]}"
                if key not in own:
                    cdf = add_indicators(await self.md.bars(symbol, own_tf[0], 300), self.s.strategy)
                    cl = cdf.iloc[-1]
                    o_bar = Bar(cdf.index[-1].to_pydatetime(), float(cl["open"]), float(cl["high"]),
                                float(cl["low"]), float(cl["close"]), spread, int(cl["st_dir"]), float(cl["atr"]))
                    o_cfg = self.s.trade_management.model_copy(deep=True)
                    o_cfg.max_trade_duration_hours = own_tf[1]
                    o_cfg.exit_on_supertrend_flip = False
                    own[key] = (o_bar, o_cfg)
                p_bar, p_cfg = own[key]
            d = on_bar_close(pos, p_bar, now_utc, p_cfg, be_buffer=be_buffer)
            if d.close_reason:
                actions.append(await self._close(p, symbol, direction, spec, d.close_reason))
            elif d.partial_fraction is not None:
                at = f"+{self.s.trade_management.partial.at_r}R"
                actions.append(await self._book_partial(p, symbol, direction, spec, d.partial_fraction, d.new_sl,
                                                        "partial", now_utc, at))
            elif d.new_sl is not None:
                actions.append(await self._move_sl(p, symbol, spec, d.new_sl, p.tp, d.sl_reason or "", now_utc))
            else:
                review[p.ticket] = (p, pos, direction, p_bar)
        if review and strategy is None and self.jev is not None and self.s.ai.jev_enabled and self.s.ai.manage.enabled:
            actions += await self._jev_review(symbol, review, bar, spec, tick, spread, now_utc)
        return actions

    # Actions -------------------------------------------------------------------------
    async def _close(self, p, symbol: str, direction: str, spec: SymbolSpec, reason: str, why: str = "") -> str:
        res = await self.ex.close_position(p.ticket, symbol, direction, p.volume, spec, reason)
        if res.ok:
            self._set_pending_reason(p.ticket, reason)
        else:
            await self.notifier.send(f"Could not close {symbol} #{p.ticket} ({reason}): {res.message}", "error",
                                     data={"ticket": p.ticket, "symbol": symbol})
        if res.ok and why:
            await self.notifier.send(f"{symbol} #{p.ticket}: closed early. {why}", kind="trade_modified",
                                     data={"ticket": p.ticket, "symbol": symbol, "reason": reason})
        return f"close {p.ticket} {reason} ok={res.ok}"

    async def _move_sl(self, p, symbol: str, spec: SymbolSpec, sl: float, tp: float, reason: str, now_utc: datetime,
                       why: str = "") -> str:
        res = await self.ex.modify_sl(p.ticket, symbol, sl, tp, spec)
        if res.ok:
            self._add_sl_history(p.ticket, {"at": now_utc.isoformat(), "sl": sl, "reason": reason})
            await self.notifier.send(f"{symbol} #{p.ticket}: SL moved to {sl:.5g} ({reason})" + (f". {why}" if why
                                                                                                  else ""),
                                     kind="trade_modified", data={"ticket": p.ticket, "symbol": symbol, "sl": sl,
                                                                  "reason": reason})
        return f"modify {p.ticket} sl={sl:.5g} {reason} ok={res.ok}"

    async def _book_partial(self, p, symbol: str, direction: str, spec: SymbolSpec, fraction: float,
                            be_sl: float | None, reason: str, now_utc: datetime, why: str = "") -> str:
        """Close ``fraction`` of the position (profit booking), then put the stop at breakeven and, with
        ``partial.remove_tp``, take the fixed target off so the rest runs on the trailing stop."""
        part = partial_volume(p.volume, fraction, spec.volume_step, spec.volume_min)
        if part <= 0:  # too small to split: make it risk-free instead
            if be_sl is None:
                return f"partial {p.ticket} skipped (volume {p.volume} too small)"
            return await self._move_sl(p, symbol, spec, be_sl, p.tp, "breakeven", now_utc,
                                       f"{p.volume} lots is too small to book half, stop to breakeven instead")
        res = await self.ex.close_position(p.ticket, symbol, direction, part, spec, reason)
        if not res.ok:
            await self.notifier.send(f"Could not book half of {symbol} #{p.ticket}: {res.message}", "error",
                                     data={"ticket": p.ticket, "symbol": symbol})
            return f"partial {p.ticket} ok=False"
        sl = be_sl if be_sl is not None else p.sl
        tp = 0.0 if self.s.trade_management.partial.remove_tp else p.tp
        mod = await self.ex.modify_sl(p.ticket, symbol, sl, tp, spec)
        self._add_sl_history(p.ticket, {"at": now_utc.isoformat(), "sl": sl, "reason": "breakeven",
                                        "partial_lots": part, "partial_price": res.price, "by": reason,
                                        "modify_ok": mod.ok})
        rest = round(p.volume - part, 8)
        await self.notifier.send(
            f"BOOKED {symbol} #{p.ticket}: closed {part} of {p.volume} lots @ {res.price} ({why or reason}). "
            f"Rest {rest} lots: stop {sl:.5g} (breakeven), "
            + ("no fixed target, trailing stop rides the move." if tp == 0 else f"target {tp:.5g}.")
            + ("" if mod.ok else f" Stop/target change FAILED: {mod.message}"),
            kind="trade_modified", data={"ticket": p.ticket, "symbol": symbol, "partial_lots": part,
                                         "price": res.price, "sl": sl, "reason": reason})
        return f"partial {p.ticket} {part} lots ok=True modify ok={mod.ok}"

    def _add_sl_history(self, ticket: int, entry: dict) -> None:
        with self.db.session() as s:
            t = s.scalar(select(Trade).where(Trade.ticket == ticket))
            if t:
                t.sl_history = [*(t.sl_history or []), entry]

    # Jev review ------------------------------------------------------------------------
    async def _jev_review(self, symbol: str, review: dict[int, tuple], bar: Bar, spec: SymbolSpec, tick, spread,
                          now_utc: datetime) -> list[str]:
        tm = self.s.trade_management
        rows = {}
        for ticket, (p, pos, direction, _) in review.items():
            price = tick.bid if direction == "buy" else tick.ask
            r = pos.initial_risk_distance
            locked = (p.sl - p.price_open) * pos.sign / r if r and p.sl else None
            hours = (now_utc - pos.open_time).total_seconds() / 3600
            rows[str(ticket)] = {
                "direction": direction, "entry": p.price_open, "stop": p.sl or None, "target": p.tp or None,
                "lots": p.volume, "open_profit_R": round((price - p.price_open) * pos.sign / r, 2) if r else None,
                "stop_locks_R": round(locked, 2) if locked is not None else None,  # < 0 = still at risk
                "stop_at_breakeven_or_better": locked is not None and locked >= 0,
                "partial_booked": pos.partial_done, "hours_open": round(hours, 1),
                "hours_left_before_time_exit": round(max(0.0, tm.max_trade_duration_hours - hours), 1),
            }
        state: dict = {"symbol": symbol, "bid": tick.bid, "ask": tick.ask, "session": trading_session(now_utc),
                       f"atr_{self.s.timeframes.entry}": round(bar.atr, 2),
                       "management_rules": {"book_half_at_R": tm.partial.at_r if tm.partial.enabled else None,
                                            "trailing_stop_atr": tm.trailing.atr_mult if tm.trailing.enabled else None,
                                            "time_exit_hours": tm.max_trade_duration_hours},
                       "positions": rows}
        if self.context is not None:
            try:
                state.update(await self.context.market_context(symbol, now_utc))
                state["past_trades"] = self.context.memory_for(symbol)
                news = getattr(self.context, "news", None)
                scores = news.usable_sentiment() if news else {}
                state["gold_sentiment"] = scores.get("XAU", "not available")
                state["usd_sentiment"] = scores.get("USD", "not available")
            except Exception as e:  # context only: Jev still sees the positions
                log.warning("manage_context_failed", symbol=symbol, error=str(e)[:200])
        try:
            answers, res = await self.jev.review(state, session_id=f"manage-{symbol}")
        except JevError as e:
            log.warning("jev_manage_failed", symbol=symbol, error=str(e)[:200])
            self._log_review(state, None, str(e))
            return [f"jev review failed: {str(e)[:80]}"]
        self._log_review(state, res)
        out = []
        for a in answers:
            if a.action == "hold":
                continue
            p, pos, direction, p_bar = review[a.ticket]
            out.append(await self._apply(a, p, pos, direction, symbol, spec, tick, spread, p_bar, now_utc))
        return out or ["jev: hold all"]

    async def _apply(self, a: ManageAnswer, p, pos: Position, direction: str, symbol: str, spec: SymbolSpec, tick,
                     spread: float, bar: Bar, now_utc: datetime) -> str:
        why = answer_text(a)
        price = tick.bid if direction == "buy" else tick.ask
        if a.action == "close":
            return await self._close(p, symbol, direction, spec, "jev_close", why)
        if a.action == "book_half":
            be = p.price_open + pos.sign * (spread + 2 * spec.point)
            be_sl = be if not p.sl or (be - p.sl) * pos.sign > 0 else None
            return await self._book_partial(p, symbol, direction, spec, self.s.trade_management.partial.fraction,
                                            be_sl, "jev_book_half", now_utc, why)
        # tighten: never looser than now, and outside the broker's minimum stop distance
        new_sl = round(price - pos.sign * self.s.ai.manage.tighten_atr_mult * bar.atr, spec.digits)
        min_gap = max(spec.stops_level * spec.point, spread)
        if p.sl and (new_sl - p.sl) * pos.sign <= 0:
            return f"tighten {p.ticket} skipped: stop already tighter"
        if (price - new_sl) * pos.sign <= min_gap:
            return f"tighten {p.ticket} skipped: too close to price"
        return await self._move_sl(p, symbol, spec, new_sl, p.tp, "jev_tighten", now_utc, why)

    def _log_review(self, state: dict, res, error: str | None = None) -> None:
        with self.db.session() as s:
            s.add(AiVerdict(kind="jev_manage", model=res.served_model if res else (self.jev.client.model
                                                                                   if self.jev else ""),
                            request=state, response=res.raw if res else {}, ok=res is not None, error=error,
                            latency_ms=res.latency_ms if res else None, cost_usd=res.cost_usd if res else None))

    # News protection --------------------------------------------------------------------
    async def protect_before_news(self, symbol: str, calendar, now_utc: datetime | None = None) -> list[str]:
        """``news.protect_open_trades``: within ``minutes_before`` of a high-impact event that blocks ``symbol``
        (Forex Factory), move every profitable open trade to breakeven, once per event. Losing trades keep their
        stop: closing them would lock in a certain loss, and the stop already caps it."""
        cfg = self.s.news.protect_open_trades
        if not cfg.enabled or calendar is None:
            return []
        now_utc = now_utc or datetime.now(UTC)
        e = calendar.next_event(symbol, now_utc)
        if e is None or e.time - now_utc > timedelta(minutes=cfg.minutes_before):
            return []
        key = f"{symbol}|{e.time.isoformat()}|{e.title}"
        if key in self.protected:
            return []
        self.protected.add(key)
        if not [p for p in await self.ex.our_positions() if p.symbol == symbol]:
            return []
        done = await self.breakeven_if_profitable(symbol, reason="news")
        mins = max(0, int((e.time - now_utc).total_seconds() // 60))
        await self.notifier.send(f"NEWS AHEAD: {e.currency} {e.title} ({e.impact}) in {mins} min (Forex Factory). "
                                 + (f"Profitable trades moved to breakeven: {', '.join(done)}." if done else
                                    "No trade in profit to protect; stops unchanged."),
                                 "warning", kind="trade_modified", data={"symbol": symbol, "event": e.title,
                                                                         "tickets": done})
        return done

    async def breakeven_if_profitable(self, symbol: str, reason: str = "failsafe") -> list[str]:
        """Fail-safe 'tighten' and pre-news protection: move SL to breakeven on profitable positions of
        ``symbol``. Recorded as a breakeven move, so the trailing stop may take over afterwards."""
        done = []
        spec: SymbolSpec = await self.spec_lookup(symbol)
        tick = await self.ex.gw.call("symbol_info_tick", symbol)
        for p in [p for p in await self.ex.our_positions() if p.symbol == symbol]:
            buy = p.type == mt5.POSITION_TYPE_BUY
            price = tick.bid if buy else tick.ask
            in_profit = (price - p.price_open) > 0 if buy else (p.price_open - price) > 0
            improves = (p.price_open > p.sl) if buy else (p.sl == 0 or p.price_open < p.sl)
            if in_profit and improves:
                res = await self.ex.modify_sl(p.ticket, symbol, p.price_open, p.tp, spec)
                if res.ok:
                    self._add_sl_history(p.ticket, {"at": datetime.now(UTC).isoformat(), "sl": p.price_open,
                                                    "reason": "breakeven", "by": reason})
                done.append(f"{p.ticket} breakeven ok={res.ok}")
        return done

    def _set_pending_reason(self, ticket: int, reason: str) -> None:
        with self.db.session() as s:
            t = s.scalar(select(Trade).where(Trade.ticket == ticket))
            if t and not t.exit_reason:
                t.exit_reason = reason

    async def reconcile(self) -> list[int]:
        """Create DB rows for open bot positions that have none. Returns the tickets added."""
        positions = await self.ex.our_positions()
        with self.db.session() as s:
            known = set(s.scalars(select(Trade.ticket).where(Trade.ticket.in_([p.ticket for p in positions]))).all())
        added = []
        for p in positions:
            if p.ticket in known:
                continue
            risk = await self.ex.position_risk(p)
            with self.db.session() as s:
                s.add(Trade(ticket=p.ticket, symbol=p.symbol, direction="buy" if p.type == mt5.POSITION_TYPE_BUY
                            else "sell", volume=p.volume, entry_price=p.price_open, sl=p.sl, tp=p.tp,
                            initial_risk=risk or 0.0, source="reconciled", sl_history=[], account_login=self.ex.login,
                            opened_at=server_to_utc(datetime.fromtimestamp(p.time, UTC))))
            added.append(p.ticket)
        if added:
            log.warning("positions_reconciled", tickets=added)
            await self.notifier.send(f"Found {len(added)} open position(s) with no record ({', '.join(map(str, added))}"
                                     "): now tracked and managed.", "warning")
        return added

    async def sync_closed(self, now_utc: datetime | None = None) -> list[Trade]:
        """Find DB trades whose MT5 position is gone, fill in exit details from deal history, notify.

        Money fields, summed over every deal of the position (entry and exit):
          * ``profit``: NET P/L, deal ``profit + swap + commission + fee`` (what the balance changed by). This is
            the meaning ``profit`` always had; ``r_multiple`` is ``profit / initial_risk``, so R is net of costs.
          * ``swap``: the swap part of it.
          * ``commission``: commission plus fees (MT5 reports them separately; both are trading costs).
        So the gross price P/L is ``profit - swap - commission``.
        """
        now_utc = now_utc or datetime.now(UTC)
        open_tickets = {p.ticket for p in await self.ex.our_positions()}
        with self.db.session() as s:
            open_rows = s.scalars(select(Trade).where(Trade.closed_at.is_(None))).all()
            candidates = [(t.id, t.ticket) for t in open_rows if t.ticket not in open_tickets]
        closed = []
        for trade_id, ticket in candidates:
            # Query by position only: with a date range MT5 ignores ``position`` and returns every deal in it,
            # including the balance deposit (a 100k deposit once showed up as the trade's "profit").
            deals = await self.ex.gw.call("history_deals_get", position=ticket)
            deals = [d for d in (deals or []) if d.position_id == ticket]
            exits = [d for d in deals if d.entry in (mt5.DEAL_ENTRY_OUT, mt5.DEAL_ENTRY_OUT_BY)]
            if not exits:
                continue  # history not synced yet; try again next cycle
            costs = deal_costs(deals)
            last = exits[-1]
            with self.db.session() as s:
                t = s.get(Trade, trade_id)
                # Deal times are broker server wall time stored as epochs (like position and bar times).
                t.closed_at = server_to_utc(datetime.fromtimestamp(last.time, UTC))
                t.exit_price = last.price
                t.profit = costs["profit"]
                t.swap = costs["swap"]
                t.commission = costs["commission"]
                t.r_multiple = round(t.profit / t.initial_risk, 3) if t.initial_risk else None
                t.exit_reason = t.exit_reason or DEAL_REASONS.get(last.reason, "other")
                closed.append(t)
            await self.notifier.send(closed_text(t, ticket), kind="trade_closed",
                                     data={"ticket": ticket, "symbol": t.symbol, "direction": t.direction,
                                           "exit_reason": t.exit_reason, "profit": t.profit, "swap": t.swap,
                                           "commission": t.commission, "r_multiple": t.r_multiple,
                                           "exit_price": t.exit_price})
        return closed


def deal_costs(deals) -> dict[str, float]:
    """Net profit, swap and commission (incl. fees) of one position's deals, rounded to cents."""
    swap = sum(float(d.swap or 0.0) for d in deals)
    commission = sum(float(d.commission or 0.0) + float(getattr(d, "fee", 0.0) or 0.0) for d in deals)
    price_pl = sum(float(d.profit or 0.0) for d in deals)
    return {"profit": round(price_pl + swap + commission, 2), "swap": round(swap, 2),
            "commission": round(commission, 2)}


def closed_text(t: Trade, ticket: int) -> str:
    """``CLOSED XAUUSD BUY #123: tp, P/L +212.40 (+2.05R), swap -12.60``; the swap part only when it is not 0."""
    text = f"CLOSED {t.symbol} {t.direction.upper()} #{ticket}: {t.exit_reason}, P/L {t.profit:+,.2f}"
    if t.r_multiple is not None:
        text += f" ({t.r_multiple:+.2f}R)"
    if t.swap:
        text += f", swap {t.swap:+,.2f}"
    return text
