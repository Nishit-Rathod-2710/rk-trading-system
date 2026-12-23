"""Future trades, for the "Pending orders" section of the dashboard's Trades page. Read only: nothing here opens,
changes or blocks a trade.

The bot does not park orders at the broker. A strategy arms a setup (a breakout, a cross, a structure break), waits
for price to come back to a level, and then sends a market order. So "pending" means:
  * ``waiting``: an armed setup that still waits for its retest (London, crossover, smc, tline),
  * ``scheduled``: the daily minimum trade, while it can still fire today,
  * ``approval``: a trade that waits for a yes on its approval card,
  * ``broker``: a real pending order in the MT5 account (for example one placed by hand).
The armed setups come from the same bar-by-bar passes that make the entries, so this list and the trades agree.
SL, TP and lots are estimates at the level: the real ones are set at the entry, and Jev may still shrink or skip it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import MetaTrader5 as mt5
import pandas as pd
from sqlalchemy import select

from fxbot.core.pipeline import BARS, Pipeline
from fxbot.indicators import add_indicators
from fxbot.logging_setup import get_logger
from fxbot.risk.limits import session_block
from fxbot.storage.models import Signal
from fxbot.strategy import filters
from fxbot.strategy.alignment import closed_trend_bars
from fxbot.strategy.research_rules import ASIA_END_HOUR, LondonParams, london_columns
from fxbot.strategy.retest import cross_bar_leg, crossover_leg, crossover_retest_masks, london_leg, london_retest_masks
from fxbot.strategy.rules import trend_direction
from fxbot.strategy.s5_rules import S5Params, s5_columns
from fxbot.strategy.setups import NAMES as SETUP_NAMES
from fxbot.strategy.setups import WINDOW, _stop, setup_leg, setup_masks, setup_params, uses_trend
from fxbot.timeutil import server_to_utc, utc_to_server

log = get_logger(__name__)
TF_MINUTES = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240, "D1": 1440}
ORDER_KINDS = {mt5.ORDER_TYPE_BUY_LIMIT: ("buy", "buy limit"), mt5.ORDER_TYPE_SELL_LIMIT: ("sell", "sell limit"),
               mt5.ORDER_TYPE_BUY_STOP: ("buy", "buy stop"), mt5.ORDER_TYPE_SELL_STOP: ("sell", "sell stop"),
               mt5.ORDER_TYPE_BUY_STOP_LIMIT: ("buy", "buy stop limit"),
               mt5.ORDER_TYPE_SELL_STOP_LIMIT: ("sell", "sell stop limit")}


def _item(kind: str, strategy: str, name: str, symbol: str, side: str | None, **kw) -> dict:
    base = {"timeframe": None, "level": None, "sl": None, "tp": None, "lots": None, "status": "", "ready": None,
            "since": None, "expires_at": None, "ticket": None}
    return {"kind": kind, "strategy": strategy, "name": name, "symbol": symbol, "side": side, **base, **kw}


def _utc(server_time: pd.Timestamp) -> datetime:
    return server_to_utc(pd.Timestamp(server_time).to_pydatetime())


def last_entry_close(last_open: pd.Timestamp, tf: str, bars_left: int, day: str | None = None,
                     hours: tuple[int, int] | None = None) -> datetime | None:
    """UTC close of the last bar on which the setup may still enter, or None when no such bar is left. ``hours``:
    entry window in UTC hours (bar open), ``day``: only bars of that UTC day."""
    step, out = timedelta(minutes=TF_MINUTES[tf]), None
    for k in range(1, bars_left + 1):
        o = _utc(last_open + k * step)
        if (hours is None or hours[0] <= o.hour < hours[1]) and (day is None or o.strftime("%Y-%m-%d") == day):
            out = o + step
    return out


class PendingView:
    def __init__(self, pipeline: Pipeline):
        self.p = pipeline
        self.s = pipeline.s

    async def _frames(self, symbol: str, etf: str, ttf: str, cache: dict):
        for tf in (etf, ttf):
            if tf not in cache:
                cache[tf] = add_indicators(await self.p.md.bars(symbol, tf, BARS), self.s.strategy)
        return cache[etf], closed_trend_bars(cache[ttf], cache[etf].index[-1], etf, ttf)

    def _decided(self) -> set[str]:
        """Setups that already had their one decision (same rule as ``Pipeline._leg_decided``)."""
        since = datetime.now(UTC) - timedelta(days=5)
        with self.p.db.session() as s:
            rows = s.scalars(select(Signal.snapshot).where(Signal.created_at >= since)).all()
        return {(r or {}).get("leg_id") for r in rows}

    async def _lots(self, symbol: str, side: str, entry: float, sl: float, equity: float | None,
                    budget: float | None, own_risk: float | None) -> float | None:
        """Largest size the risk settings allow, before Jev."""
        if not equity:
            return None
        base = self.s.risk.risk_per_trade_pct
        try:
            spec = await self.p.spec(symbol)
            size = await self.p.ex.size(symbol, side, entry, sl, spec, equity, (own_risk or base) / base, budget)
            return size.lots
        except Exception as e:  # an estimate for display: the row is still useful without it
            log.debug("pending_lots_failed", symbol=symbol, error=str(e)[:120])
            return None

    async def _waiting(self, symbol: str, name: str, strategy: str, etf: str, w: pd.DataFrame, armed: dict,
                       level: float, sl: float, tp_r: float, max_bars: int, leg: str, decided: set, checks: list,
                       equity, budget, own_risk=None, day=None, hours=None) -> dict | None:
        """One armed setup as a row, or None when it can no longer become a trade."""
        left = max_bars - (len(w) - 1 - armed["src"])
        until = last_entry_close(w.index[-1], etf, left, day, hours)
        if until is None or leg in decided:
            return None
        side = "buy" if armed["side"] > 0 else "sell"
        risk = (level - sl) * armed["side"]
        if not risk > 0:
            return None
        why = next((c for c in checks if c), None)
        step = timedelta(minutes=TF_MINUTES[etf])
        return _item("waiting", strategy, name, symbol, side, timeframe=etf, level=round(level, 5), sl=round(sl, 5),
                     tp=round(level + armed["side"] * tp_r * risk, 5),
                     lots=await self._lots(symbol, side, level, sl, equity, budget, own_risk),
                     status=why or "Checks pass now, waiting for price to come back to the level", ready=why is None,
                     since=_utc(w.index[armed["src"]]) + step, expires_at=until)

    async def _london(self, symbol, cache, decided, equity, budget) -> dict | None:
        st, etf, ttf = self.s.strategy, self.s.timeframes.entry, self.s.timeframes.trend
        if st.rule_set != "london" or not st.retest.enabled:
            return None
        entry, trend = await self._frames(symbol, etf, ttf, cache)
        lc = st.london
        prm = LondonParams(lc.trend, lc.sl, lc.tp_r, lc.end_hour)
        w = london_columns(entry).iloc[-(st.retest.max_bars + 40):]
        armed: dict = {}
        london_retest_masks(w, prm, st.retest, armed)
        if not armed:
            return None
        last, up = w.iloc[-1], armed["side"] > 0
        hi, lo, day = float(last["asia_hi"]), float(last["asia_lo"]), str(last["utc_day"])
        side = "buy" if up else "sell"
        against = prm.trend == "trend" and trend_direction(trend, st) != ("up" if up else "down")
        checks = [f"Blocked for now: against the {ttf} trend" if against else None,
                  self._check(side, trend, entry)]
        return await self._waiting(
            symbol, "London breakout", "london", etf, w, armed, hi if up else lo,
            (lo if up else hi) if prm.sl == "range" else (hi + lo) / 2, prm.tp_r, st.retest.max_bars,
            london_leg(symbol, day, "up" if up else "down"), decided, checks, equity, budget, day=day,
            hours=(ASIA_END_HOUR, prm.end_hour))

    async def _crossover(self, symbol, name, cx, cache, decided, equity, budget) -> dict | None:
        st = self.s.strategy
        if not cx.enabled or not st.retest.enabled:
            return None
        base, trend = await self._frames(symbol, cx.entry, cx.trend, cache)
        prm = S5Params("cross", trend="trend" if cx.trend_filter else "none", sl_atr=cx.sl_atr, tp_r=cx.tp_r,
                       pair=cx.pair)
        w = s5_columns(base).iloc[-(st.retest.max_bars + 40):]
        armed: dict = {}
        crossover_retest_masks(w, prm, st.retest, armed)
        if not armed:
            return None
        last, up = w.iloc[-1], armed["side"] > 0
        level, atr = float(last[f"cx_f_{cx.pair}"]), float(last["atr"])
        against = cx.trend_filter and trend_direction(trend, st) != ("up" if up else "down")
        checks = [f"Blocked for now: against the {cx.trend} trend" if against else None,
                  self._check("buy" if up else "sell", trend, base) if cx.filters else None]
        side, src = "up" if up else "down", armed["src"]
        leg = (crossover_leg(symbol, str(w["utc_day"].iloc[src]), side) if cx.one_per_day else
               cross_bar_leg(symbol, name, w.index[src], side))
        return await self._waiting(
            symbol, f"EMA / SMA {cx.pair} crossover", name, cx.entry, w, armed, level,
            level - armed["side"] * cx.sl_atr * atr, cx.tp_r, st.retest.max_bars, leg, decided, checks,
            equity, budget, own_risk=cx.risk_pct)

    async def _setup(self, symbol, kind, cfg, cache, decided, equity, budget) -> dict | None:
        st = self.s.strategy
        entry, trend = await self._frames(symbol, cfg.entry, cfg.trend, cache)
        prm = setup_params(kind, cfg)
        w = entry.iloc[-WINDOW:]
        m = setup_masks(w, prm)
        armed = m.notes.get("armed")
        if not armed:  # zone and emafib enter on the signal bar itself: they never wait
            return None
        up, sign, atr = armed["side"] > 0, armed["side"], float(w["atr"].iloc[-1])
        level = float(armed["level"])
        sl = float(_stop(level, armed["ref"] - sign * prm.sl_buf_atr * atr, sign, atr, prm))
        against = uses_trend(prm) and trend_direction(trend, st) != ("up" if up else "down")
        checks = [f"Blocked for now: against the {cfg.trend} trend" if against else None,
                  self._check("buy" if up else "sell", trend, entry) if cfg.filters else None]
        return await self._waiting(
            symbol, SETUP_NAMES[kind], kind, cfg.entry, w, armed, level, sl, prm.tp_r, prm.max_bars,
            setup_leg(symbol, prm, m, w, armed["src"], up), decided, checks, equity, budget, own_risk=cfg.risk_pct,
            hours=prm.hours)

    def _check(self, side: str, trend, entry) -> str | None:
        why, _ = filters.check(side, trend, entry, self.s.strategy)
        return None if why is None else "Blocked for now: " + why.removeprefix("indicators: ")

    async def _daily_min(self, symbol, cache, trades_today: int, now: datetime) -> dict | None:
        dm = self.s.strategy.daily_min
        if not dm.enabled or trades_today > 0 or now.hour >= dm.until_utc_hour or utc_to_server(now).weekday() >= 5:
            return None
        _, trend = await self._frames(symbol, self.s.timeframes.entry, self.s.timeframes.trend, cache)
        t = trend.iloc[-1]
        side = "buy" if t["ema_fast"] > t["ema_slow"] else "sell"
        day = now.replace(minute=0, second=0, microsecond=0)
        return _item("scheduled", "daily_min", "Daily minimum trade", symbol, side,
                     timeframe=self.s.timeframes.entry, since=day.replace(hour=dm.after_utc_hour),
                     expires_at=day.replace(hour=0) + timedelta(hours=dm.until_utc_hour),
                     status=f"Opens at market price from {dm.after_utc_hour:02d}:00 UTC, only if no other trade opens "
                            "first. Side follows the trend at that moment")

    async def _broker_orders(self) -> list[dict]:
        out = []
        for o in await self.p.ex.gw.call("orders_get") or ():
            if o.type not in ORDER_KINDS or o.symbol not in self.s.symbols:
                continue
            side, label = ORDER_KINDS[o.type]
            exp = getattr(o, "time_expiration", 0)
            out.append(_item("broker", "broker", f"MT5 {label}", o.symbol, side, level=float(o.price_open),
                             sl=float(o.sl) or None, tp=float(o.tp) or None, lots=float(o.volume_current),
                             status="Order placed at the broker", ready=True, ticket=int(o.ticket),
                             since=server_to_utc(datetime.fromtimestamp(o.time_setup, UTC)) if o.time_setup else None,
                             expires_at=server_to_utc(datetime.fromtimestamp(exp, UTC)) if exp else None))
        return out

    def _approvals(self) -> list[dict]:
        return [_item("approval", "approval", "Waiting for your approval", pa.card.symbol, pa.card.direction,
                      timeframe=pa.signal.timeframe, level=pa.card.entry, sl=pa.card.sl, tp=pa.card.tp,
                      lots=pa.card.lots_full, status="Approve or reject it on the Overview page or in Telegram",
                      expires_at=pa.card.expires_at) for pa in self.p.approvals.values()]

    async def build(self, equity: float | None, budget: float | None, trades_today: int,
                    now: datetime | None = None) -> dict:
        """``budget``: open-risk room left in % of equity. A part that fails is reported in ``errors``, the rest is
        still shown."""
        now = now or datetime.now(UTC)
        items, errors, blocked = self._approvals(), [], None

        async def add(label: str, coro) -> None:
            try:
                got = await coro
            except Exception as e:
                log.warning("pending_part_failed", part=label, error=str(e)[:200])
                errors.append(label)
                return
            items.extend(got if isinstance(got, list) else [got] if got else [])

        await add("MT5 orders", self._broker_orders())
        for symbol in self.s.symbols:
            ok, why = self.p.state.can_open_new_trades(symbol)
            blocked = blocked or (None if ok else why) or session_block(utc_to_server(now), self.s.risk.session)
            cache: dict = {}
            decided = self._decided()
            await add("London breakout", self._london(symbol, cache, decided, equity, budget))
            for name, cx in self.s.strategy.crossovers.items():
                await add(f"Crossover {cx.entry}", self._crossover(symbol, name, cx, cache, decided, equity, budget))
            for kind, cfg in self.s.strategy.setups.items():
                if cfg.enabled:
                    await add(kind, self._setup(symbol, kind, cfg, cache, decided, equity, budget))
            await add("Daily minimum trade", self._daily_min(symbol, cache, trades_today, now))
        items = [i for i in items if i["expires_at"] is None or i["expires_at"] > now]
        order = {"broker": 0, "approval": 1, "waiting": 2, "scheduled": 3}
        items.sort(key=lambda i: (order[i["kind"]], i["expires_at"] or datetime.max.replace(tzinfo=UTC)))
        return {"items": items, "blocked": blocked, "errors": errors, "updated_at": now}


__all__ = ["PendingView", "last_entry_close"]
