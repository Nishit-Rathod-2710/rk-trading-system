"""Symbol alias layer: the bot uses config names (XAUUSD), the broker may call it XAUUSD.m or GOLD.

``with_alias`` wraps a gateway so every symbol name going to MT5 is translated to the broker's name, and symbol
names coming back (positions, deals, symbol info) are translated back to the config name. Doing it in one wrapper
keeps the rest of the code (pipeline, manager, executor, Telegram) free of alias handling.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

# MT5 functions that take a symbol name, and where it sits.
SYMBOL_ARG0 = {"symbol_select", "symbol_info", "symbol_info_tick", "copy_rates_from_pos", "copy_rates_from",
               "copy_rates_range", "copy_ticks_from", "copy_ticks_range", "market_book_add", "market_book_get",
               "market_book_release"}
SYMBOL_ARG1 = {"order_calc_profit", "order_calc_margin"}
REQUEST_ARG0 = {"order_check", "order_send"}
# Results whose objects carry a symbol name (attribute) that must be mapped back.
RESULT_SYMBOL = {"positions_get": "symbol", "orders_get": "symbol", "history_deals_get": "symbol",
                 "history_orders_get": "symbol", "symbol_info": "name"}


def _replace(obj: Any, attr: str, value: str) -> Any:
    data = obj._asdict() if hasattr(obj, "_asdict") else dict(vars(obj))
    data[attr] = value
    return SimpleNamespace(**data)


class AliasGateway:
    """Delegates everything to ``inner``; only ``call`` / ``call_sync`` translate symbol names."""

    def __init__(self, inner, alias: dict[str, str]):
        self.inner = inner
        self.to_broker = {k: v for k, v in alias.items() if k != v}
        self.to_config = {v: k for k, v in self.to_broker.items()}

    def __getattr__(self, name):  # last_none_error, connect_sync, shutdown, account_summary_sync, ...
        return getattr(self.inner, name)

    def _args(self, fn: str, args: tuple, kwargs: dict) -> tuple[tuple, dict]:
        b = self.to_broker
        if fn in SYMBOL_ARG0 and args:
            args = (b.get(args[0], args[0]), *args[1:])
        elif fn in SYMBOL_ARG1 and len(args) > 1:
            args = (args[0], b.get(args[1], args[1]), *args[2:])
        elif fn in REQUEST_ARG0 and args and isinstance(args[0], dict) and "symbol" in args[0]:
            args = ({**args[0], "symbol": b.get(args[0]["symbol"], args[0]["symbol"])}, *args[1:])
        if "symbol" in kwargs:
            kwargs = {**kwargs, "symbol": b.get(kwargs["symbol"], kwargs["symbol"])}
        return args, kwargs

    def _back(self, fn: str, result):
        attr = RESULT_SYMBOL.get(fn)
        if attr is None or result is None:
            return result
        c = self.to_config

        def fix(o):
            name = getattr(o, attr, None)
            return _replace(o, attr, c[name]) if name in c else o

        if fn == "symbol_info":
            return fix(result)
        return tuple(fix(o) for o in result)

    async def call(self, fn: str, *args, **kwargs):
        args, kwargs = self._args(fn, args, kwargs)
        # kwargs are forwarded only as given: the real gateway drops an empty **{} (order_check/order_send fix).
        return self._back(fn, await self.inner.call(fn, *args, **kwargs))

    def call_sync(self, fn: str, *args, **kwargs):
        args, kwargs = self._args(fn, args, kwargs)
        return self._back(fn, self.inner.call_sync(fn, *args, **kwargs))


def with_alias(gw, alias: dict[str, str]):
    """``gw`` itself when no symbol is renamed, else an ``AliasGateway`` around it."""
    return AliasGateway(gw, alias) if any(k != v for k, v in alias.items()) else gw
