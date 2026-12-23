"""In-memory stand-in for the MT5 gateway, for tests of the executor, pipeline and live manager."""

from __future__ import annotations

import itertools
import time
from types import SimpleNamespace

import MetaTrader5 as mt5
import numpy as np
import pandas as pd

from fxbot.mt5.market_data import TIMEFRAMES

TF_BY_CODE = {v: k for k, v in TIMEFRAMES.items()}


def frame_to_rates(df: pd.DataFrame) -> np.ndarray:
    dtype = [("time", "<i8"), ("open", "<f8"), ("high", "<f8"), ("low", "<f8"), ("close", "<f8"),
             ("tick_volume", "<u8"), ("spread", "<i4"), ("real_volume", "<u8")]
    out = np.zeros(len(df), dtype=dtype)
    out["time"] = (df.index.tz_convert("UTC").tz_localize(None) - pd.Timestamp(0)) // pd.Timedelta(seconds=1)
    for c in ("open", "high", "low", "close", "tick_volume", "spread", "real_volume"):
        out[c] = df[c].to_numpy()
    return out


class FakeGateway:
    def __init__(self, *, demo=True, equity=100_000.0, symbols=None, loss_per_lot_override=None,
                 margin_mode=mt5.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING, leverage=100):
        self.demo = demo
        self.equity = equity
        self.margin_mode = margin_mode
        self.leverage = leverage
        # Server-time epoch (about UTC+2) stamped on new positions, increasing per order.
        self.clock = int(time.time()) + 2 * 3600
        self.symbols = symbols or {}  # name -> SimpleNamespace(symbol_info fields)
        self.ticks = {}  # name -> (bid, ask)
        self.frames = {}  # (name, tf) -> DataFrame including one extra "forming" bar
        self.positions = []
        # The account's opening deposit, as on a real demo account (position_id 0, not a trade).
        self.deals = [SimpleNamespace(position_id=0, entry=mt5.DEAL_ENTRY_IN, type=mt5.DEAL_TYPE_BALANCE, time=0,
                                      price=0.0, profit=equity, commission=0.0, swap=0.0, fee=0.0, reason=0)]
        self.sent = []
        self.checks = []
        self.send_script = []  # list of retcodes to return before succeeding
        self.check_retcode = 0
        self.loss_per_lot_override = loss_per_lot_override or {}
        self._ids = itertools.count(1000)

    async def call(self, fn, *args, **kwargs):
        return getattr(self, fn)(*args, **kwargs)

    def call_sync(self, fn, *args, **kwargs):
        return getattr(self, fn)(*args, **kwargs)

    # Account / symbols ----------------------------------------------------------
    def account_info(self):
        used = sum(self.order_calc_margin(0, p.symbol, p.volume, p.price_open) for p in self.positions)
        return SimpleNamespace(login=1, trade_mode=mt5.ACCOUNT_TRADE_MODE_DEMO if self.demo else
                               mt5.ACCOUNT_TRADE_MODE_REAL, equity=self.equity, balance=self.equity,
                               currency="USD", margin=used, margin_free=self.equity - used,
                               margin_mode=self.margin_mode, leverage=self.leverage)

    algo_enabled = True
    check_returns_none = False

    def terminal_info(self):
        return SimpleNamespace(trade_allowed=self.algo_enabled, connected=True, commondata_path="")

    def last_error(self):
        return (-2, "Invalid arguments")

    def symbol_select(self, name, enable=True):
        return name in self.symbols

    def symbol_info(self, name):
        return self.symbols.get(name)

    def symbol_info_tick(self, name):
        bid, ask = self.ticks[name]
        return SimpleNamespace(bid=bid, ask=ask, time=0)

    def copy_rates_from_pos(self, name, tf, start, count):
        df = self.frames[(name, TF_BY_CODE[tf])]
        sub = df.iloc[max(0, len(df) - start - count): len(df) - start]
        return frame_to_rates(sub)

    def order_calc_margin(self, otype, name, volume, price):
        """CFD-leverage margin, as XAUUSD on MetaQuotes-Demo: 1.0 lot needs about the price in USD at 1:100."""
        info = self.symbols[name]
        return volume * info.trade_contract_size * price / self.leverage

    def order_calc_profit(self, otype, name, volume, price_open, price_close):
        if name in self.loss_per_lot_override:
            return -self.loss_per_lot_override[name] * volume
        info = self.symbols[name]
        sign = 1 if otype == mt5.ORDER_TYPE_BUY else -1
        return (price_close - price_open) * sign * info.trade_contract_size * volume

    # Orders -------------------------------------------------------------------------
    def order_check(self, req):
        self.checks.append(req)
        if self.check_returns_none:
            return None
        return SimpleNamespace(retcode=self.check_retcode, comment="check")

    def order_send(self, req):
        self.sent.append(req)
        if self.send_script:
            code = self.send_script.pop(0)
            return SimpleNamespace(retcode=code, comment=f"code {code}", order=0, deal=0, price=0.0, volume=0.0)
        if req["action"] == mt5.TRADE_ACTION_SLTP:
            for p in self.positions:
                if p.ticket == req["position"]:
                    p.sl, p.tp = req["sl"], req["tp"]
            return SimpleNamespace(retcode=mt5.TRADE_RETCODE_DONE, comment="done", order=0, deal=0, price=0.0,
                                   volume=0.0)
        ticket = next(self._ids)
        if "position" in req:  # close
            pos = next(p for p in self.positions if p.ticket == req["position"])
            closed = min(float(req["volume"]), pos.volume)
            if closed < pos.volume - 1e-9:  # partial close: MT5 keeps the ticket with the volume left
                pos.volume = round(pos.volume - closed, 8)
            else:
                self.positions.remove(pos)
            sign = 1 if pos.type == mt5.POSITION_TYPE_BUY else -1
            profit = (req["price"] - pos.price_open) * sign * self.symbols[pos.symbol].trade_contract_size * closed
            self.deals.append(SimpleNamespace(position_id=pos.ticket, entry=mt5.DEAL_ENTRY_OUT, time=0,
                                              price=req["price"], profit=profit, commission=0.0, swap=0.0, fee=0.0,
                                              reason=mt5.DEAL_REASON_EXPERT))
            return SimpleNamespace(retcode=mt5.TRADE_RETCODE_DONE, comment="closed", order=ticket, deal=ticket,
                                   price=req["price"], volume=req["volume"])
        ptype = mt5.POSITION_TYPE_BUY if req["type"] == mt5.ORDER_TYPE_BUY else mt5.POSITION_TYPE_SELL
        self.clock += 60
        self.positions.append(SimpleNamespace(ticket=ticket, symbol=req["symbol"], type=ptype, volume=req["volume"],
                                              price_open=req["price"], sl=req["sl"], tp=req["tp"],
                                              magic=req["magic"], time=self.clock, profit=0.0))
        return SimpleNamespace(retcode=mt5.TRADE_RETCODE_DONE, comment="done", order=ticket, deal=ticket,
                               price=req["price"], volume=req["volume"])

    orders = ()  # real pending orders in the account

    def orders_get(self, **kw):
        return tuple(self.orders)

    def positions_get(self, **kw):
        return tuple(self.positions)

    def history_deals_get(self, *dates, position=None):
        # Like real MT5: with a date range the ``position`` filter is ignored (balance deals come back too).
        if dates or position is None:
            return tuple(self.deals)
        return tuple(d for d in self.deals if d.position_id == position)

    def broker_close(self, ticket, price, reason=mt5.DEAL_REASON_SL):
        """Simulate the broker closing a position at SL/TP."""
        pos = next(p for p in self.positions if p.ticket == ticket)
        self.positions.remove(pos)
        sign = 1 if pos.type == mt5.POSITION_TYPE_BUY else -1
        profit = (price - pos.price_open) * sign * self.symbols[pos.symbol].trade_contract_size * pos.volume
        self.deals.append(SimpleNamespace(position_id=ticket, entry=mt5.DEAL_ENTRY_OUT, time=0, price=price,
                                          profit=profit, commission=-3.5, swap=0.0, fee=0.0, reason=reason))


def symbol_ns(name="EURUSD", digits=5, point=0.00001, contract=100_000, base="EUR", quote="USD", tick_value=1.0,
              filling_mode=1):
    return SimpleNamespace(name=name, digits=digits, point=point, trade_tick_size=point, trade_tick_value=tick_value,
                           volume_min=0.01, volume_max=100.0, volume_step=0.01, trade_stops_level=0,
                           filling_mode=filling_mode, trade_contract_size=contract, currency_base=base,
                           currency_profit=quote, trade_mode=mt5.SYMBOL_TRADE_MODE_FULL)


def gold_ns(name="XAUUSD"):
    """XAUUSD as measured on MetaQuotes-Demo (G0): 2 digits, 100 oz contract, FOK+IOC filling, and a WRONG
    tick_value of 0.1: order_calc_profit (100 USD per lot per 1 USD move) is the real number."""
    return symbol_ns(name, 2, 0.01, 100, "XAU", "USD", tick_value=0.1, filling_mode=3)
