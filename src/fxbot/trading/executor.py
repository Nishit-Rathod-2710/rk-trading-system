"""Order execution on MT5 (PLAN Phase 6).

Safety rules, checked right before every order send:
  * the terminal's account must match ``settings.account_type`` (a live account is refused unless the
    settings say live AND ``allow_live`` is true)
  * the kill switch must be off (closing and protective SL changes are still allowed)
  * every entry carries a broker-side SL and TP
  * free margin after the new trade stays above ``risk.min_free_margin_pct`` of equity (``order_calc_margin``;
    gold leverage is often lower than forex)
  * on a netting account (one position per symbol) a second position on the same symbol is refused
Sizing uses MT5's own ``order_calc_profit`` for the loss at SL (the broker's real number). The
``tick_value`` field is wrong for some symbols on MetaQuotes-Demo (XAUUSD reports 0.1, real value 1.0).
Symbol names are config names; the gateway's alias layer (``mt5.alias``) maps them to the broker's names.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

import MetaTrader5 as mt5

from fxbot.config import Settings
from fxbot.core.state import RunState
from fxbot.logging_setup import get_logger
from fxbot.mt5.gateway import MT5Gateway
from fxbot.mt5.market_data import SymbolSpec
from fxbot.risk.sizing import SizeResult, lot_ceiling, size_from_loss_per_lot
from fxbot.risk.verification import MarginCheck, check_free_margin
from fxbot.storage.db import Database
from fxbot.storage.models import OrderLog

log = get_logger(__name__)

MAGIC = 26_11_09
DEVIATION_POINTS = 10
RETRY_CODES = {mt5.TRADE_RETCODE_REQUOTE, mt5.TRADE_RETCODE_PRICE_CHANGED, mt5.TRADE_RETCODE_PRICE_OFF,
               mt5.TRADE_RETCODE_CONNECTION, mt5.TRADE_RETCODE_TIMEOUT}
OK_CODES = {mt5.TRADE_RETCODE_DONE, mt5.TRADE_RETCODE_PLACED, mt5.TRADE_RETCODE_DONE_PARTIAL}
HINTS = {
    mt5.TRADE_RETCODE_CLIENT_DISABLES_AT: "Algo Trading is switched off in the MT5 toolbar",
    mt5.TRADE_RETCODE_MARKET_CLOSED: "market closed",
    mt5.TRADE_RETCODE_NO_MONEY: "not enough free margin",
    mt5.TRADE_RETCODE_INVALID_STOPS: "SL/TP too close to price (stops level)",
    mt5.TRADE_RETCODE_INVALID_VOLUME: "invalid volume",
    mt5.TRADE_RETCODE_TRADE_DISABLED: "trading disabled for the symbol",
}


class ExecutionError(RuntimeError):
    pass


@dataclass
class OrderResult:
    ok: bool
    retcode: int | None
    message: str
    ticket: int | None = None
    price: float | None = None
    volume: float | None = None
    attempts: int = 0
    details: dict = field(default_factory=dict)


def filling_mode(spec: SymbolSpec) -> int:
    """Pick an allowed filling mode from the symbol's bitmask (1 = FOK, 2 = IOC)."""
    if spec.filling_mode & 1:
        return mt5.ORDER_FILLING_FOK
    if spec.filling_mode & 2:
        return mt5.ORDER_FILLING_IOC
    return mt5.ORDER_FILLING_RETURN


class Executor:
    def __init__(self, settings: Settings, gw: MT5Gateway, state: RunState, db: Database):
        self.s = settings
        self.gw = gw
        self.state = state
        self.db = db
        self.netting = False  # set by check_account_mode() at startup
        self.login: int | None = None  # MT5 login of the terminal, set by assert_account_allowed()

    # Guards ---------------------------------------------------------------------
    async def assert_account_allowed(self) -> None:
        a = await self.gw.call("account_info")
        if a is None:
            raise ExecutionError("account info unavailable")
        self.login = int(a.login) if getattr(a, "login", None) is not None else None
        is_demo = a.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO
        if self.s.account_type == "demo" and not is_demo:
            raise ExecutionError(f"terminal is logged into a LIVE account ({a.login}) but settings say demo")
        if not is_demo and not self.s.allow_live:
            raise ExecutionError("live account and allow_live is false")

    async def check_account_mode(self) -> str | None:
        """Several positions on one symbol need a hedging account. On a netting account MT5 merges them into one,
        so force one position per symbol and return a warning for the user (None when all is fine)."""
        a = await self.gw.call("account_info")
        mode = getattr(a, "margin_mode", None)
        if mode is None or mode == mt5.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING:
            self.netting = False
            return None
        self.netting = True
        r = self.s.risk
        if r.max_positions_per_symbol > 1:
            old, r.max_positions_per_symbol = r.max_positions_per_symbol, 1
            msg = (f"Account {getattr(a, 'login', '?')} is a NETTING account (margin mode {mode}): MT5 would merge "
                   f"positions, so max_positions_per_symbol is forced from {old} to 1.")
            log.warning("netting_account", mode=mode, old=old)
            return msg
        return None

    # Sizing ---------------------------------------------------------------------
    async def loss_per_lot(self, symbol: str, direction: str, entry: float, sl: float) -> float:
        otype = mt5.ORDER_TYPE_BUY if direction == "buy" else mt5.ORDER_TYPE_SELL
        p = await self.gw.call("order_calc_profit", otype, symbol, 1.0, entry, sl)
        if p is None:
            raise ExecutionError(f"order_calc_profit failed for {symbol}")
        return abs(float(p))

    async def size(self, symbol: str, direction: str, entry: float, sl: float, spec: SymbolSpec, equity: float,
                   factor: float, max_risk_pct: float | None = None, manual: bool = False,
                   lots_left: float | None = None) -> SizeResult:
        """``max_risk_pct``: what is left of the total open-risk cap; the trade's risk is capped to it. ``manual``: a
        trade placed by hand, which has its own lot cap (``risk.manual_max_lots``). ``lots_left``: what is left of the
        total for all open bot trades (``risk.max_total_bot_lots``)."""
        r = self.s.risk
        per_trade = r.manual_lot_cap if manual else r.max_lots
        if lots_left is not None:
            per_trade = lots_left if per_trade is None else min(per_trade, lots_left)
        lpl = await self.loss_per_lot(symbol, direction, entry, sl)
        return size_from_loss_per_lot(equity, self.s.risk.risk_per_trade_pct, lpl, spec, factor, max_risk_pct,
                                      lot_ceiling(equity, r.max_lots_per_1000_equity, per_trade),
                                      self.s.risk.min_lot_budget_multiple)

    async def position_risk(self, p) -> float | None:
        """Money an open position loses if its SL is hit now (0 once the SL locks in breakeven or better).
        None when the position has no SL."""
        if not p.sl:
            return None
        otype = mt5.ORDER_TYPE_BUY if p.type == mt5.POSITION_TYPE_BUY else mt5.ORDER_TYPE_SELL
        pnl = await self.gw.call("order_calc_profit", otype, p.symbol, float(p.volume), p.price_open, p.sl)
        if pnl is None:
            raise ExecutionError(f"order_calc_profit failed for {p.symbol} #{p.ticket}")
        return max(0.0, -float(pnl))

    async def position_now(self, p) -> tuple[bool | None, float | None]:
        """(in profit at the price the position would close at now, money the account loses from now if its SL is hit).
        The second is above ``position_risk`` while the trade is in profit: the open profit goes too. None = unknown."""
        tick = await self.gw.call("symbol_info_tick", p.symbol)
        if tick is None:
            return None, None
        buy = p.type == mt5.POSITION_TYPE_BUY
        price = tick.bid if buy else tick.ask
        in_profit = (price - p.price_open) * (1 if buy else -1) > 0
        if not p.sl:
            return in_profit, None
        drop = await self.gw.call("order_calc_profit", mt5.ORDER_TYPE_BUY if buy else mt5.ORDER_TYPE_SELL, p.symbol,
                                  float(p.volume), price, p.sl)
        return in_profit, None if drop is None else max(0.0, -float(drop))

    async def margin_check(self, symbol: str, direction: str, volume: float, price: float) -> MarginCheck:
        """Free margin left after a new trade, from the broker's own ``order_calc_margin``."""
        otype = mt5.ORDER_TYPE_BUY if direction == "buy" else mt5.ORDER_TYPE_SELL
        need = await self.gw.call("order_calc_margin", otype, symbol, float(volume), price)
        a = await self.gw.call("account_info")
        if need is None or a is None:
            return MarginCheck(False, f"order_calc_margin failed for {symbol} {volume} lots")
        return check_free_margin(float(a.equity), float(a.margin_free), float(need),
                                 self.s.risk.min_free_margin_pct)

    # Orders ---------------------------------------------------------------------
    def _log(self, symbol: str, action: str, request: dict, res, ticket: int | None = None) -> None:
        with self.db.session() as s:
            s.add(OrderLog(symbol=symbol, action=action, request={k: v for k, v in request.items()},
                           retcode=getattr(res, "retcode", None), comment=getattr(res, "comment", None),
                           ticket=ticket or getattr(res, "order", None)))

    async def _send(self, symbol: str, action: str, build, max_attempts: int = 3) -> OrderResult:
        """``build()`` returns a fresh request (fresh price) for each attempt."""
        last = None
        ti = await self.gw.call("terminal_info")
        if ti is not None and not ti.trade_allowed:
            return OrderResult(False, mt5.TRADE_RETCODE_CLIENT_DISABLES_AT,
                               "Algo Trading is switched off in the MT5 toolbar (click it so it turns green)")
        for attempt in range(1, max_attempts + 1):
            req = await build()
            check = await self.gw.call("order_check", req)
            if check is None or check.retcode not in (0, mt5.TRADE_RETCODE_DONE):
                code = getattr(check, "retcode", None)
                if check is None:  # MT5 gave no result: the gateway captured last_error() right after the call
                    err = getattr(self.gw, "last_none_error", None) or await self.gw.call("last_error")
                    msg = f"MT5 returned no result, last_error {err}"
                else:
                    msg = HINTS.get(code, check.comment or f"retcode {code}")
                self._log(symbol, action + ":check", req, check)
                log.warning("order_check_failed", symbol=symbol, action=action, retcode=code, message=msg)
                return OrderResult(False, code, f"order_check: {msg}", attempts=attempt)
            res = await self.gw.call("order_send", req)
            self._log(symbol, action, req, res)
            if res is not None and res.retcode in OK_CODES:
                return OrderResult(True, res.retcode, res.comment, ticket=res.order or res.deal, price=res.price,
                                   volume=res.volume, attempts=attempt)
            last = res
            code = getattr(res, "retcode", None)
            if code not in RETRY_CODES:
                break
            await asyncio.sleep(0.5 * attempt)
        code = getattr(last, "retcode", None)
        return OrderResult(False, code, HINTS.get(code, getattr(last, "comment", "order_send failed")),
                           attempts=max_attempts)

    async def open_market(self, symbol: str, direction: str, volume: float, sl: float, tp: float, spec: SymbolSpec,
                          comment: str) -> OrderResult:
        await self.assert_account_allowed()
        if self.state.kill_switch_on:
            return OrderResult(False, None, "kill switch engaged")
        if not sl or not tp:
            return OrderResult(False, None, "refusing an order without SL and TP")
        if self.netting and any(p.symbol == symbol for p in await self.our_positions()):
            return OrderResult(False, None, f"netting account: a {symbol} position is already open")
        tick = await self.gw.call("symbol_info_tick", symbol)
        if tick is None:
            return OrderResult(False, None, f"no price for {symbol}")
        mc = await self.margin_check(symbol, direction, volume, tick.ask if direction == "buy" else tick.bid)
        if not mc.ok:
            log.warning("margin_refused", symbol=symbol, volume=volume, reason=mc.reason)
            return OrderResult(False, None, f"margin check: {mc.reason}")
        otype = mt5.ORDER_TYPE_BUY if direction == "buy" else mt5.ORDER_TYPE_SELL

        async def build():
            tick = await self.gw.call("symbol_info_tick", symbol)
            if tick is None:
                raise ExecutionError(f"no tick for {symbol}")
            price = tick.ask if direction == "buy" else tick.bid
            return {
                "action": mt5.TRADE_ACTION_DEAL, "symbol": symbol, "volume": float(volume), "type": otype,
                "price": price, "sl": round(sl, spec.digits), "tp": round(tp, spec.digits),
                "deviation": DEVIATION_POINTS, "magic": MAGIC, "comment": comment[:31],
                "type_time": mt5.ORDER_TIME_GTC, "type_filling": filling_mode(spec),
            }

        res = await self._send(symbol, "open", build)
        if res.ok:
            # The order ticket of a market deal is also the position ticket in MT5 netting/hedging modes.
            res.details["position"] = res.ticket
        log.info("order_open", symbol=symbol, direction=direction, volume=volume, ok=res.ok, retcode=res.retcode,
                 message=res.message, price=res.price)
        return res

    async def modify_sl(self, ticket: int, symbol: str, sl: float, tp: float, spec: SymbolSpec) -> OrderResult:
        async def build():
            return {"action": mt5.TRADE_ACTION_SLTP, "position": ticket, "symbol": symbol,
                    "sl": round(sl, spec.digits), "tp": round(tp, spec.digits), "magic": MAGIC}

        res = await self._send(symbol, "modify", build, max_attempts=2)
        log.info("order_modify", ticket=ticket, sl=sl, ok=res.ok, retcode=res.retcode, message=res.message)
        return res

    async def close_position(self, ticket: int, symbol: str, direction: str, volume: float, spec: SymbolSpec,
                             reason: str) -> OrderResult:
        otype = mt5.ORDER_TYPE_SELL if direction == "buy" else mt5.ORDER_TYPE_BUY

        async def build():
            tick = await self.gw.call("symbol_info_tick", symbol)
            price = tick.bid if direction == "buy" else tick.ask
            return {"action": mt5.TRADE_ACTION_DEAL, "position": ticket, "symbol": symbol, "volume": float(volume),
                    "type": otype, "price": price, "deviation": DEVIATION_POINTS * 3, "magic": MAGIC,
                    "comment": f"fxbot close {reason}"[:31], "type_time": mt5.ORDER_TIME_GTC,
                    "type_filling": filling_mode(spec)}

        res = await self._send(symbol, "close", build)
        log.info("order_close", ticket=ticket, reason=reason, ok=res.ok, retcode=res.retcode, message=res.message)
        return res

    async def our_positions(self) -> list:
        pos = await self.gw.call("positions_get")
        return [p for p in (pos or []) if p.magic == MAGIC]

    async def close_all(self, reason: str, specs: dict[str, SymbolSpec]) -> list[OrderResult]:
        results = []
        for p in await self.our_positions():
            direction = "buy" if p.type == mt5.POSITION_TYPE_BUY else "sell"
            spec = specs.get(p.symbol)
            if spec is None:
                from fxbot.mt5.market_data import SymbolSpec as _S

                spec = _S.from_info(await self.gw.call("symbol_info", p.symbol))
            results.append(await self.close_position(p.ticket, p.symbol, direction, p.volume, spec, reason))
        return results
