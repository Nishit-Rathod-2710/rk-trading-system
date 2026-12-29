"""Live open-position manager: same decisions as the backtester (trading.management), applied via MT5.

Broker-side SL/TP do the intrabar exits. At each entry-timeframe bar close this module applies
partial profit booking / breakeven / trailing / time exit / Supertrend-flip exit, then lets Jev review each open
trade like a human trader (``ai.jev_manage``: hold, tighten, book half, close; it can only take risk off), and
records positions the broker closed. Before a high-impact news event it moves profitable trades to breakeven.

Two rules of 29 Dec 2026 work on top of that:
  * ``trail_live`` runs every few seconds on the live price (``trade_management.live_trail``), between bar closes,
  * ``book_consolidation`` books part of the profit when price goes flat (``trade_management.consolidation``).
Because the live stop can move while a slower step (Jev's review) is still waiting, every stop change goes through
``_modify``: one at a time, on the position as it is at that moment, and never looser than the stop it has now.

Every ticket is handled on its own (gold may hold up to N positions on one symbol): its own DB row, initial SL,
breakeven flag, open time and close sync. ``reconcile`` adds a DB row for any bot position the DB does not know
(for example after a crash between order send and DB write), so it is managed and synced like the others.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import MetaTrader5 as mt5
import pandas as pd
from sqlalchemy import select

from fxbot.ai.jev import JevError
from fxbot.ai.jev_manage import JevManager, ManageAnswer, answer_text
from fxbot.ai.snapshot import trading_session
from fxbot.config import Settings
from fxbot.core.notifier import Notifier, no_telegram
from fxbot.indicators import add_indicators
from fxbot.logging_setup import get_logger
from fxbot.mt5.market_data import MarketData, SymbolSpec
from fxbot.storage.db import Database
from fxbot.storage.models import AiVerdict, StateKV, Trade
from fxbot.timeutil import server_to_utc
from fxbot.trading.executor import Executor
from fxbot.trading.management import (
    SAFE_SL_REASONS,
    Bar,
    Holding,
    Position,
    consolidation_due,
    consolidation_flags,
    on_bar_close,
    on_live_price,
    partial_volume,
    plan_consolidation,
)

log = get_logger(__name__)
TRAIL_RETRY = timedelta(seconds=30)  # after the broker refused a live stop change, leave that trade alone this long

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
        self._sl_lock = asyncio.Lock()  # one stop change at a time (bar close, live trailing, Jev, news)
        self._trail_wait: dict[int, datetime] = {}  # ticket -> no live trailing before this time (broker refused)
        self._trail_failed: set[int] = set()  # tickets whose refused stop change was already reported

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
                           initial_sl=initial_sl, breakeven_done=be_done or partial_done, partial_done=partial_done,
                           can_split=self._can_split(p, spec))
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
                actions.append(await self._move_sl(p, symbol, spec, d.new_sl, d.sl_reason or "", now_utc))
            else:
                review[p.ticket] = (p, pos, direction, p_bar)
        if strategy is None:
            done = await self.book_consolidation(symbol, df, spec, now_utc)
            actions += done.values()
            review = {t: v for t, v in review.items() if t not in done}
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

    async def _modify(self, ticket: int, symbol: str, spec: SymbolSpec, sl: float | None, tp: float | None = None):
        """Change the stop and / or target of one position, as it is right now. ``sl`` is dropped when the position
        already has the same or a tighter stop; ``tp`` None keeps the current target (0 removes it). Returns the order
        result, or None when there was nothing to change or the position is gone."""
        async with self._sl_lock:
            cur = next((q for q in await self.ex.our_positions() if q.ticket == ticket), None)
            if cur is None:
                return None
            sign = 1 if cur.type == mt5.POSITION_TYPE_BUY else -1
            if sl is not None and cur.sl and (round(sl, spec.digits) - cur.sl) * sign <= 0:
                sl = None
            if tp is not None and abs(tp - cur.tp) < spec.point / 2:
                tp = None
            if sl is None and tp is None:
                return None
            return await self.ex.modify_sl(ticket, symbol, cur.sl if sl is None else sl, cur.tp if tp is None else tp,
                                           spec)

    @staticmethod
    def _can_split(p, spec: SymbolSpec, fraction: float = 0.5) -> bool:
        return partial_volume(p.volume, fraction, spec.volume_step, spec.volume_min) > 0

    async def _move_sl(self, p, symbol: str, spec: SymbolSpec, sl: float, reason: str, now_utc: datetime,
                       why: str = "") -> str:
        res = await self._modify(p.ticket, symbol, spec, sl)
        if res is None:
            return f"modify {p.ticket} skipped: stop already as tight, or trade closed"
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
            return await self._move_sl(p, symbol, spec, be_sl, "breakeven", now_utc,
                                       f"{p.volume} lots is too small to book half, stop to breakeven instead")
        res = await self.ex.close_position(p.ticket, symbol, direction, part, spec, reason)
        if not res.ok:
            await self.notifier.send(f"Could not book half of {symbol} #{p.ticket}: {res.message}", "error",
                                     data={"ticket": p.ticket, "symbol": symbol})
            return f"partial {p.ticket} ok=False"
        mod = await self._modify(p.ticket, symbol, spec, be_sl,
                                 0.0 if self.s.trade_management.partial.remove_tp else None)
        cur = next((q for q in await self.ex.our_positions() if q.ticket == p.ticket), p)
        sl, tp = cur.sl, cur.tp
        mod_ok = mod is None or mod.ok  # None: the stop and target were already right
        self._add_sl_history(p.ticket, {"at": now_utc.isoformat(), "sl": sl, "reason": "breakeven",
                                        "partial_lots": part, "partial_price": res.price, "by": reason,
                                        "modify_ok": mod_ok})
        rest = round(p.volume - part, 8)
        await self.notifier.send(
            f"BOOKED {symbol} #{p.ticket}: closed {part} of {p.volume} lots @ {res.price} ({why or reason}). "
            f"Rest {rest} lots: stop {sl:.5g} (breakeven), "
            + ("no fixed target, trailing stop rides the move." if tp == 0 else f"target {tp:.5g}.")
            + ("" if mod_ok else f" Stop/target change FAILED: {mod.message}"),
            kind="trade_modified", data={"ticket": p.ticket, "symbol": symbol, "partial_lots": part,
                                         "price": res.price, "sl": sl, "reason": reason})
        return f"partial {p.ticket} {part} lots ok=True modify ok={mod_ok}"

    def _add_sl_history(self, ticket: int, entry: dict) -> None:
        with self.db.session() as s:
            t = s.scalar(select(Trade).where(Trade.ticket == ticket))
            if t:
                t.sl_history = [*(t.sl_history or []), entry]

    # Live trailing stop ----------------------------------------------------------------
    async def trail_live(self, symbol: str, now_utc: datetime | None = None) -> list[str]:
        """``trade_management.live_trail``, run every few seconds: from ``start_profit`` on, the stop follows the live
        price and the target of a bot trade moves out to ``target_r`` (a target set by hand stays). Telegram hears when
        it starts; the later steps go to the dashboard and the log only."""
        cfg = self.s.trade_management.live_trail
        now_utc = now_utc or datetime.now(UTC)
        positions = [p for p in await self.ex.our_positions() if p.symbol == symbol] if cfg.enabled else []
        if not positions:
            return []
        tick = await self.ex.gw.call("symbol_info_tick", symbol)
        if tick is None or not tick.bid or not tick.ask:
            return []
        out = []
        for p in positions:
            buy = p.type == mt5.POSITION_TYPE_BUY
            price = tick.bid if buy else tick.ask
            if (price - p.price_open) * (1 if buy else -1) < cfg.start_profit - 1e-9 or \
                    now_utc < self._trail_wait.get(p.ticket, now_utc):
                continue
            with self.db.session() as s:
                t = s.scalar(select(Trade).where(Trade.ticket == p.ticket))
                first_sl, by_hand = (t.sl, t.source == "manual") if t else (p.sl, False)
                running = bool(t and any(h.get("by") == "live_trail" for h in (t.sl_history or [])))
            pos = Position(symbol, "buy" if buy else "sell", p.price_open, p.sl, p.tp, p.volume, now_utc, 0.0,
                           initial_sl=first_sl)
            d = on_live_price(pos, price, cfg, move_target=not by_hand)
            if d.new_sl is None and d.new_tp is None:
                continue
            spec: SymbolSpec = await self.spec_lookup(symbol)
            res = await self._modify(p.ticket, symbol, spec, d.new_sl, d.new_tp)
            if res is None:
                continue
            if not res.ok:
                self._trail_wait[p.ticket] = now_utc + TRAIL_RETRY
                log.warning("live_trail_refused", ticket=p.ticket, sl=d.new_sl, tp=d.new_tp, message=res.message)
                if p.ticket not in self._trail_failed:
                    self._trail_failed.add(p.ticket)
                    await self.notifier.send(f"Could not trail the stop of {symbol} #{p.ticket}: {res.message}. Trying "
                                             "again; the old stop stays in place.", "error",
                                             data={"ticket": p.ticket, "symbol": symbol})
                out.append(f"trail {p.ticket} ok=False")
                continue
            self._trail_failed.discard(p.ticket)
            sl, tp = d.new_sl if d.new_sl is not None else p.sl, d.new_tp if d.new_tp is not None else p.tp
            self._add_sl_history(p.ticket, {"at": now_utc.isoformat(), "sl": sl, "tp": tp, "reason": "trailing",
                                            "by": "live_trail", "price": price})
            gain, locked = ((x - p.price_open) * pos.sign for x in (price, sl))
            text = f"{symbol} #{p.ticket}: " + ("SL moved" if running else "TRAILING STOP ON, SL moved") + \
                f" to {sl:.2f} (profit {gain:+.2f}, locked {locked:+.2f})" + \
                (f", target moved out to {tp:.2f} ({cfg.target_r:g}R)" if d.new_tp is not None else "")
            data = {"ticket": p.ticket, "symbol": symbol, "sl": sl, "tp": tp, "reason": "trailing"}
            await self.notifier.send(text, kind="trade_modified", data=no_telegram(data) if running else data)
            out.append(f"trail {p.ticket} sl={sl:.2f} ok=True")
        return out

    # Consolidation ---------------------------------------------------------------------
    def _booked_at(self, symbol: str) -> pd.Timestamp | None:
        with self.db.session() as s:
            row = s.get(StateKV, f"consolidation_booked:{symbol}")
            return pd.Timestamp(row.value["bar"]) if row else None

    def _set_booked_at(self, symbol: str, bar: pd.Timestamp) -> None:
        key, value = f"consolidation_booked:{symbol}", {"bar": bar.isoformat()}
        with self.db.session() as s:
            row = s.get(StateKV, key)
            if row is None:
                s.add(StateKV(key=key, value=value))
            else:
                row.value = value

    async def book_consolidation(self, symbol: str, df: pd.DataFrame, spec: SymbolSpec,
                                 now_utc: datetime) -> dict[int, str]:
        """``trade_management.consolidation``, at a main bar close: when price went flat, book part of the profit (see
        ``plan_consolidation``), once per flat stretch. ``df``: closed entry bars with indicators. Returns the action
        per ticket. The bar of the last booking is kept in the database, so a restart does not book twice."""
        cfg = self.s.trade_management.consolidation
        if not cfg.enabled or len(df) <= cfg.bars:
            return {}
        flags = consolidation_flags(df, cfg)
        if not consolidation_due(flags, cfg, self._booked_at(symbol)):
            return {}
        tick = await self.ex.gw.call("symbol_info_tick", symbol)
        if tick is None:
            return {}
        began = server_to_utc(df.index[-cfg.bars].to_pydatetime())
        fraction = self.s.trade_management.partial.fraction
        open_now, holdings = {}, []
        for p in [p for p in await self.ex.our_positions() if p.symbol == symbol]:
            buy = p.type == mt5.POSITION_TYPE_BUY
            with self.db.session() as s:
                t = s.scalar(select(Trade).where(Trade.ticket == p.ticket))
                opened = _aware(t.opened_at) if t else server_to_utc(datetime.fromtimestamp(p.time, UTC))
                booked = bool(t and p.volume < (t.volume or 0) - 1e-9)
            profit = (tick.bid - p.price_open) if buy else (p.price_open - tick.ask)
            open_now[p.ticket] = (p, "buy" if buy else "sell")
            holdings.append(Holding(p.ticket, profit, self._can_split(p, spec, fraction), booked, opened <= began))
        width = float(df["high"].iloc[-cfg.bars:].max() - df["low"].iloc[-cfg.bars:].min())
        why = f"price is flat: {width:.2f} range over the last {cfg.bars} bars"
        out = {}
        for ticket, action in plan_consolidation(holdings, cfg).items():
            p, direction = open_now[ticket]
            sign = 1 if direction == "buy" else -1
            be = p.price_open + sign * (tick.ask - tick.bid + 2 * spec.point)
            if action == "close":
                out[ticket] = await self._close(p, symbol, direction, spec, "consolidation", f"Profit booked, {why}.")
            elif action == "split":
                out[ticket] = await self._book_partial(p, symbol, direction, spec, fraction, be, "consolidation",
                                                       now_utc, why)
            elif not p.sl or (be - p.sl) * sign > 0:
                out[ticket] = await self._move_sl(p, symbol, spec, be, "breakeven", now_utc, why)
        if any("ok=True" in a for a in out.values()):
            self._set_booked_at(symbol, df.index[-1])
        return out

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
                                            "live_trailing_stop": f"from +{tm.live_trail.start_profit:g} in price, "
                                            f"{tm.live_trail.gap_start:g} narrowing to {tm.live_trail.gap_end:g} "
                                            "behind" if tm.live_trail.enabled else None,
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
        return await self._move_sl(p, symbol, spec, new_sl, "jev_tighten", now_utc, why)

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
                res = await self._modify(p.ticket, symbol, spec, p.price_open)
                if res is None:  # the live trailing stop got there first, or the trade just closed
                    continue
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
