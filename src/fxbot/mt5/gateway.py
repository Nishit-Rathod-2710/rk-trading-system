"""Single-thread MT5 gateway.

The MetaTrader5 package is blocking and not thread-safe, so every call is run on one
dedicated worker thread. Async code uses ``await gw.call(...)``; scripts and the backtester
can use ``gw.call_sync(...)``. The gateway reconnects automatically with backoff.
"""

from __future__ import annotations

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import MetaTrader5 as mt5

from fxbot.config import Secrets
from fxbot.logging_setup import get_logger

log = get_logger(__name__)


class MT5Error(RuntimeError):
    pass


@dataclass
class AccountSummary:
    login: int
    server: str
    company: str
    currency: str
    balance: float
    equity: float
    margin_free: float
    leverage: int
    is_demo: bool
    trade_allowed: bool  # account allows trading (broker side)
    expert_allowed: bool  # account allows EAs / API trading
    terminal_algo_enabled: bool  # the "Algo Trading" button in the MT5 toolbar


class MT5Gateway:
    def __init__(self, secrets: Secrets, connect_timeout_ms: int = 60_000):
        self.secrets = secrets
        self.connect_timeout_ms = connect_timeout_ms
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mt5")
        self._connected = False
        self.last_none_error: tuple | None = None  # last_error() captured right after a call returned None

    # Worker-thread internals -------------------------------------------------
    def _initialize(self) -> None:
        kwargs: dict[str, Any] = {"path": self.secrets.mt5_terminal_path, "timeout": self.connect_timeout_ms}
        if self.secrets.mt5_login:
            kwargs["login"] = int(self.secrets.mt5_login)
            if self.secrets.mt5_password:
                kwargs["password"] = self.secrets.mt5_password.get_secret_value()
            if self.secrets.mt5_server:
                kwargs["server"] = self.secrets.mt5_server
        if not mt5.initialize(**kwargs):
            err = mt5.last_error()
            mt5.shutdown()
            raise MT5Error(f"MT5 initialize failed: {err}")
        self._connected = True
        info = mt5.account_info()
        log.info("mt5_connected", login=getattr(info, "login", None), server=getattr(info, "server", None))

    def _ensure(self, retries: int = 3) -> None:
        if self._connected:
            ti = mt5.terminal_info()
            if ti is not None and ti.connected:
                return
            log.warning("mt5_connection_lost", last_error=mt5.last_error())
            self._connected = False
            mt5.shutdown()
        delay = 2.0
        for attempt in range(1, retries + 1):
            try:
                self._initialize()
                return
            except MT5Error as e:
                log.warning("mt5_connect_retry", attempt=attempt, error=str(e))
                if attempt == retries:
                    raise
                time.sleep(delay)
                delay *= 2

    def _run(self, fn_name: str, *args, **kwargs):
        self._ensure()
        fn = getattr(mt5, fn_name)
        # order_check/order_send reject an empty **{} with (-2, "Unnamed arguments not allowed") and return None,
        # so only pass kwargs when there are some.
        result = fn(*args, **kwargs) if kwargs else fn(*args)
        if result is None:
            # Read the error now: any later MT5 call (even terminal_info) resets it to (1, "Success").
            self.last_none_error = mt5.last_error()
            if self.last_none_error[0] != 1 and fn_name not in ("order_send", "order_check"):  # 1 = RES_S_OK
                log.debug("mt5_call_none", fn=fn_name, error=self.last_none_error)
        return result

    # Public API --------------------------------------------------------------
    def call_sync(self, fn_name: str, *args, **kwargs):
        return self._executor.submit(self._run, fn_name, *args, **kwargs).result()

    async def call(self, fn_name: str, *args, **kwargs):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, lambda: self._run(fn_name, *args, **kwargs))

    def connect_sync(self) -> None:
        self._executor.submit(self._ensure).result()

    def last_error_sync(self):
        return self._executor.submit(mt5.last_error).result()

    def account_summary_sync(self) -> AccountSummary:
        a = self.call_sync("account_info")
        t = self.call_sync("terminal_info")
        if a is None or t is None:
            raise MT5Error(f"account/terminal info unavailable: {self.last_error_sync()}")
        return AccountSummary(
            login=a.login,
            server=a.server,
            company=a.company,
            currency=a.currency,
            balance=a.balance,
            equity=a.equity,
            margin_free=a.margin_free,
            leverage=a.leverage,
            is_demo=a.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO,
            trade_allowed=bool(a.trade_allowed),
            expert_allowed=bool(a.trade_expert),
            terminal_algo_enabled=bool(t.trade_allowed),
        )

    def shutdown(self) -> None:
        def _stop():
            mt5.shutdown()
            self._connected = False

        self._executor.submit(_stop).result()
        self._executor.shutdown(wait=True)
