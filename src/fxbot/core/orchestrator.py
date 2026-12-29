"""Live orchestrator: wires everything together and runs the periodic loops.

Loops (each catches and reports its own errors so one failure never stops the others):
  * bars       (10 s)  new closed entry bar per symbol -> manage open positions, then run the pipeline
  * kill flag  (2 s)   kill switch engaged (Telegram /stopall, MT5 panel button, risk) -> close everything
  * sync       (30 s)  record broker-closed trades, expire approvals, heartbeat
  * equity     (5 min) equity snapshot
  * news       calendar hourly, headlines + sentiment every ``sentiment_refresh_minutes``
  * snapshot   (2 s)   rebuild the shared status snapshot; the panel loop (3 s) writes it to the MT5 panel file
  * web                the dashboard (FastAPI on uvicorn, Phase G4) when ``dashboard.enabled``; isolated: a crash
                       is logged and reported, trading continues

Shared layer (Phase G3): every notification goes onto the event bus (``self.bus``) and is fanned out to Telegram,
the log and the dashboard; every action goes through ``self.control`` (ControlService), with an actor for the
audit log; ``self.snapshots`` holds the status snapshot all channels read. The web server (G4) uses
``orch.control``, ``orch.snapshots``, ``orch.bus``, ``orch.db`` and ``orch.settings``.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fxbot.ai.jev import JevClient
from fxbot.ai.jev_gate import JevGate
from fxbot.ai.jev_manage import JevManager
from fxbot.ai.openrouter import OpenRouterClient
from fxbot.config import PROJECT_ROOT, Secrets, Settings
from fxbot.control.actions import ControlService
from fxbot.core.events import Event, EventBus, Subscription, run_subscriber
from fxbot.core.notifier import ApprovalCard, BusNotifier, Notifier, log_event, no_telegram, should_announce
from fxbot.core.pipeline import Pipeline
from fxbot.core.snapshot_service import SnapshotService
from fxbot.core.state import RunState
from fxbot.dashboard.status_writer import PanelBridge
from fxbot.indicators.core import atr as atr_series
from fxbot.logging_setup import get_logger
from fxbot.mt5.alias import with_alias
from fxbot.mt5.gateway import MT5Gateway
from fxbot.mt5.market_data import TIMEFRAMES, BarCloseTracker, MarketData, rates_to_frame
from fxbot.news.service import NewsService
from fxbot.risk.limits import in_daily_break
from fxbot.storage.db import Database
from fxbot.storage.models import EquitySnapshot, StateKV
from fxbot.timeutil import utc_to_server
from fxbot.trading.executor import Executor
from fxbot.trading.failsafe import JumpDetector, JumpEvent, assess_health
from fxbot.trading.live_manager import LiveManager

log = get_logger(__name__)
KILL_FLAG = PROJECT_ROOT / "data" / "kill.flag"


async def _forward_to(notifier: Notifier, ev: Event) -> None:
    """Bus subscriber for a plain notifier passed to the orchestrator (old interface, e.g. tests)."""
    if ev.kind == "approval_created":
        await notifier.approval(ApprovalCard.from_dict(ev.data["approval"]))
    elif should_announce(ev):
        await notifier.send(ev.text, ev.level)


class Orchestrator:
    def __init__(self, settings: Settings, secrets: Secrets, notifier: Notifier | None = None):
        self.s = settings
        self.secrets = secrets
        self.db = Database(settings.storage.db_file())
        self.state = RunState(self.db, KILL_FLAG)
        # Config symbol names everywhere; the alias layer maps them to the broker's names (e.g. XAUUSD.m).
        self.gw = with_alias(MT5Gateway(secrets), settings.symbol_alias)
        self.md = MarketData(self.gw)
        self.ex = Executor(settings, self.gw, self.state, self.db)
        self.bus = EventBus()
        self.notifier = BusNotifier(self.bus)
        # Subscribers: the log always; a notifier passed in either attaches itself to the bus (Telegram's
        # ``attach``) or gets the events forwarded through its old send / approval interface.
        self._subs: list[tuple[Subscription, Callable]] = [(self.bus.subscribe("log"), log_event)]
        if notifier is not None and not hasattr(notifier, "attach"):
            self._subs.append((self.bus.subscribe("notifier"), lambda ev: _forward_to(notifier, ev)))
        key = secrets.openrouter_api_key.get_secret_value() if secrets.openrouter_api_key else None
        llm = OpenRouterClient(key, settings.ai.base_url, timeout=60) if key else None
        self.news = NewsService(settings, self.db, llm, PROJECT_ROOT / "data" / "news_history")
        jev_client = JevClient(key, settings.ai.jev_model, settings.ai.jev_base,
                               timeout=settings.ai.timeout_seconds) if key else None
        self.jev = JevGate(jev_client, settings.ai.confidence, settings.ai.strong_confidence_min) if key else None
        self.pipeline = Pipeline(settings, self.db, self.state, self.md, self.ex, self.notifier, self.news, self.jev)
        self.manager = LiveManager(settings, self.db, self.md, self.ex, self.notifier, self.pipeline.spec,
                                   jev=JevManager(jev_client, settings.ai.manage.min_prob) if key else None,
                                   context=self.pipeline)
        self.control = ControlService(settings, self.db, self.state, self.ex, self.pipeline, self.manager, self.bus,
                                      md=self.md)
        self.started_at = datetime.now(UTC)
        self.snapshots = SnapshotService(settings, self.db, self.state, self.ex, self.pipeline, self.news,
                                         self.started_at, ai_configured=key is not None)
        self.tracker = BarCloseTracker()
        self.jumps = JumpDetector(settings.failsafe.jump.atr_mult, settings.failsafe.jump.window_seconds)
        self.atr: dict[str, float] = {}
        self.panel: PanelBridge | None = None
        self._stop = asyncio.Event()
        # name -> interval_s, last_run_at, error times (24 h), last_error, last_error_at (dashboard System page)
        self.loop_stats: dict[str, dict] = {}
        self.web = None  # dashboard.server.WebServer while the dashboard runs
        self._web_task: asyncio.Task | None = None

    @property
    def settings(self) -> Settings:
        return self.s

    # Lifecycle -----------------------------------------------------------------
    async def start(self) -> None:
        await asyncio.get_running_loop().run_in_executor(None, self.gw.connect_sync)
        await self.ex.assert_account_allowed()
        acct = await self.gw.call("account_info")
        if self.pipeline.check_account_switch(int(acct.login), float(acct.equity)):
            await self.notifier.send(
                f"New account {acct.login} (equity {acct.equity:,.2f} {acct.currency}): start and peak equity reset "
                "for the loss limits, and Jev's trade memory starts empty for this account.", "warning",
                kind="warning")
        mode_warning = await self.ex.check_account_mode()
        if mode_warning:
            await self.notifier.send(mode_warning, "warning", kind="warning")
        for sym in self.s.symbols:
            await self.pipeline.spec(sym)
            await self._refresh_atr(sym)
        ti = await self.gw.call("terminal_info")
        self.panel = PanelBridge(Path(ti.commondata_path) / "Files")
        # News problems must not block startup. Each step runs on its own, so a calendar failure (for example a 429
        # from the rate-limited export) does not also skip headlines and sentiment; the blackout then uses the
        # events stored by earlier downloads.
        for step in (lambda: self.news.refresh_calendar(force=True), self.news.refresh_headlines,
                     self.news.refresh_sentiment):
            try:
                await step()
            except Exception as e:
                log.warning("news_startup_failed", error=str(e)[:200])
                await self.notifier.send(f"News startup problem: {str(e)[:150]}", "warning", data=no_telegram())
        await self.manager.reconcile()
        a = await self.gw.call("account_info")
        await self.notifier.send(
            f"{self.s.display_name} started: mode {self.s.mode}, account {a.login} "
            f"({'DEMO' if a.trade_mode == 0 else 'LIVE'}), "
            f"equity {a.equity:,.2f} {a.currency}, symbols {', '.join(self.s.symbols)}, "
            f"kill switch {'ON' if self.state.kill_switch_on else 'off'}. Listening for commands: send /help."
            + (f" Dashboard: {self.dashboard_url}" if self.s.dashboard.enabled else ""))

    @property
    def dashboard_url(self) -> str:
        d = self.s.dashboard
        host = f"[{d.host}]" if ":" in d.host else d.host
        if d.host in ("0.0.0.0", "[::]", "::"):
            host = "77.216.191.189"  # listening on every address
        return f"{'https' if d.tls else 'http'}://{host}:{d.port}/"

    async def run(self) -> None:
        sub_tasks = [asyncio.create_task(run_subscriber(sub, fn)) for sub, fn in self._subs]
        try:
            await self.start()
        except BaseException:
            await self._stop_subscribers(sub_tasks)
            raise
        loops = [
            self._every(10, self.check_bars, "bars"),
            self._every(2, self.check_kill_switch, "kill"),
            self._every(30, self.sync, "sync"),
            self._every(300, self.snapshot_equity, "equity"),
            self._every(2, self.refresh_snapshot, "snapshot"),
            self._every(3, self.write_panel, "panel"),
            self._every(2, self.check_jumps, "jump"),
            self._every(self.s.trade_management.live_trail.check_seconds, self.trail_stops, "trail"),
            self._every(30, self.check_health, "health"),
            # News was refreshed in start(), so these wait one interval before their first run.
            self._every(max(self.s.news.refresh_minutes, 30) * 60, self.news.refresh_calendar, "calendar", True),
            self._every(self.s.news.sentiment_refresh_minutes * 60, self.refresh_news, "news", True),
        ]
        tasks = [asyncio.create_task(c) for c in loops]
        if self.s.dashboard.enabled:
            self._web_task = asyncio.create_task(self._run_web())
        await self._stop.wait()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._stop_web()
        try:
            await self.shutdown()
        finally:
            await self._stop_subscribers(sub_tasks)

    async def _stop_subscribers(self, tasks: list[asyncio.Task]) -> None:
        """Let the log (and a forwarded notifier) handle what is queued, then stop them."""
        try:
            await asyncio.wait_for(asyncio.gather(*(sub.join() for sub, _ in self._subs)), timeout=5)
        except TimeoutError:
            pass
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def stop(self) -> None:
        self._stop.set()

    async def shutdown(self) -> None:
        await self.notifier.send(f"{self.s.display_name} stopping. Open positions keep their broker-side SL/TP.",
                                 "warning")
        await self.news.aclose()
        await asyncio.get_running_loop().run_in_executor(None, self.gw.shutdown)

    # Dashboard web server --------------------------------------------------------
    async def _run_web(self) -> None:
        """Run the dashboard until shutdown. Isolated like the loops: any failure is logged and reported and
        never reaches the trading loops. After a failure it is restarted every ``dashboard.restart_seconds``
        (0 = never): one alert when it goes down, one when it is back."""
        stat = self.loop_stats.setdefault("web", {"interval_s": None, "last_run_at": datetime.now(UTC),
                                                  "errors": deque(), "last_error": None, "last_error_at": None,
                                                  "ok": True})
        retry_s = self.s.dashboard.restart_seconds
        down_since: datetime | None = None
        attempts = 0
        while not self._stop.is_set():
            serve: asyncio.Task | None = None
            try:
                from fxbot.dashboard.server import WebServer

                self.web = WebServer(self)
                if down_since is None:
                    log.info("dashboard_starting", url=self.dashboard_url, remote=self.s.dashboard.remote)
                serve = asyncio.create_task(self.web.serve())
                while not serve.done():  # watch for the bind, to report a recovery
                    if down_since is not None and self.web.server.started:
                        mins = int((datetime.now(UTC) - down_since).total_seconds() // 60)
                        down_since, attempts = None, 0
                        stat.update(ok=True)
                        log.info("dashboard_recovered", url=self.dashboard_url, down_min=mins)
                        await self._web_notify(f"Dashboard web server is back after {mins} min: {self.dashboard_url}",
                                               "info")
                    await asyncio.wait({serve}, timeout=0.5)
                await serve
                if self._stop.is_set():
                    return
                raise RuntimeError("web server stopped by itself (port already in use?)")
            except asyncio.CancelledError:
                raise
            except (Exception, SystemExit) as e:  # uvicorn exits with SystemExit on a bind failure: trading goes on
                msg = str(e)[:300] if not isinstance(e, SystemExit) else f"uvicorn exited (code {e.code})"
                now = datetime.now(UTC)
                stat.update(last_error=msg or type(e).__name__, last_error_at=now, ok=False)
                stat["errors"].append(now)
                attempts += 1
                if down_since is None:
                    down_since = now
                    log.error("dashboard_failed", error=msg)
                    then = (f"Retrying every {retry_s:g} s." if retry_s > 0 else
                            "Restart the bot to bring it back.")
                    await self._web_notify(f"Dashboard web server stopped: {msg}. Trading continues; Telegram and "
                                           f"the MT5 panel still work. {then}", "error")
                else:
                    log.info("dashboard_retry_failed", attempt=attempts, error=msg)
            finally:
                if serve is not None and not serve.done():
                    serve.cancel()
                    await asyncio.gather(serve, return_exceptions=True)
            if retry_s <= 0:
                return
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=retry_s)
            except TimeoutError:
                pass

    async def _web_notify(self, text: str, level: str) -> None:
        try:
            await self.notifier.send(text, level, data=no_telegram())
        except Exception:  # reporting must not fail the web task either
            pass

    async def _stop_web(self) -> None:
        task, self._web_task = self._web_task, None
        if task is None:
            return
        if self.web is not None:
            self.web.stop()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=8)
        except (TimeoutError, asyncio.CancelledError):
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        except Exception as e:
            log.warning("dashboard_stop_error", error=str(e)[:200])

    async def _every(self, seconds: float, fn: Callable[[], Awaitable], name: str, delay_first: bool = False) -> None:
        failures = 0
        stat = self.loop_stats.setdefault(name, {"interval_s": seconds, "last_run_at": None, "errors": deque(),
                                                 "last_error": None, "last_error_at": None, "ok": True})
        if delay_first:
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=seconds)
                return
            except TimeoutError:
                pass
        while not self._stop.is_set():
            try:
                await fn()
                failures = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:
                failures += 1
                now = datetime.now(UTC)
                stat["errors"].append(now)
                while stat["errors"] and now - stat["errors"][0] > timedelta(hours=24):
                    stat["errors"].popleft()
                stat.update(last_error=str(e)[:300], last_error_at=now)
                log.exception("loop_error", loop=name, error=str(e)[:300])
                if failures in (1, 5, 20):
                    await self.notifier.send(f"Error in {name} loop (x{failures}): {str(e)[:200]}", "error",
                                             data=no_telegram({"loop": name}))
            stat.update(last_run_at=datetime.now(UTC), ok=failures == 0)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=seconds)
            except TimeoutError:
                pass

    # Loops --------------------------------------------------------------------
    async def check_bars(self) -> None:
        tf = self.s.timeframes.entry
        for sym in self.s.symbols:
            rates = await self.gw.call("copy_rates_from_pos", sym, TIMEFRAMES[tf], 1, 1)  # last closed bar
            if rates is None or len(rates) == 0:
                continue
            last_closed = rates_to_frame(rates).index[-1]
            if not self.tracker.update(sym, tf, last_closed):
                await self._fast_crossover_bar(sym, managed=False)
                continue
            await self._refresh_atr(sym)
            actions = await self.manager.manage_symbol(sym)
            outcome = await self.pipeline.on_bar_close(sym)
            if outcome.status == "skipped" and outcome.signal_id is not None:
                # Dashboard feed only: Telegram never announced skipped signals (they are in /signals).
                self.bus.publish(Event("signal_skipped", f"{sym} signal skipped: {outcome.reason}", "info",
                                       {"symbol": sym, "signal_id": outcome.signal_id, "reason": outcome.reason}))
            log.info("bar_closed", symbol=sym, bar=str(last_closed), outcome=outcome.status, reason=outcome.reason,
                     manage=actions)
            await self._crossover_bar(sym)
            await self._setup_bars(sym)
            await self._fast_crossover_bar(sym, managed=True)
            await self._daily_min_bar(sym)

    async def _daily_min_bar(self, sym: str) -> None:
        """Daily minimum trade: tried at each entry-bar close, after the other strategies had their chance."""
        if not self.s.strategy.daily_min.enabled:
            return
        outcome = await self.pipeline.on_bar_close_daily_min(sym)
        if outcome.status == "skipped" and outcome.signal_id is not None:
            self.bus.publish(Event("signal_skipped", f"{sym} daily minimum trade skipped: {outcome.reason}", "info",
                                   {"symbol": sym, "signal_id": outcome.signal_id, "reason": outcome.reason}))
        log.info("daily_min_bar", symbol=sym, outcome=outcome.status, reason=outcome.reason)

    async def _setup_bars(self, sym: str) -> None:
        """Price-action setups (``strategy.setups``): each one at the close of its own entry bar."""
        for kind, cfg in self.s.strategy.setups.items():
            if not cfg.enabled:
                continue
            rates = await self.gw.call("copy_rates_from_pos", sym, TIMEFRAMES[cfg.entry], 1, 1)
            if rates is None or len(rates) == 0:
                continue
            last = rates_to_frame(rates).index[-1]
            if not self.tracker.update(sym, f"setup:{kind}:{cfg.entry}", last):
                continue
            outcome = await self.pipeline.on_bar_close_setup(sym, kind)
            if outcome.status == "skipped" and outcome.signal_id is not None:
                self.bus.publish(Event("signal_skipped", f"{sym} {kind} signal skipped: {outcome.reason}", "info",
                                       {"symbol": sym, "signal_id": outcome.signal_id, "reason": outcome.reason}))
            log.info("setup_bar_closed", symbol=sym, setup=kind, bar=str(last), outcome=outcome.status,
                     reason=outcome.reason)

    async def _fast_crossover_bar(self, sym: str, managed: bool) -> None:
        """``strategy.crossover_m5``: its bars close between the main entry bars, so it is looked at on every check.
        Its open trades are managed first, on the same bar (``managed``: the main bar close just did that)."""
        name = "crossover_m5"
        await self._crossover_bar(sym, name, manage=not managed)

    async def _crossover_bar(self, sym: str, name: str = "crossover", manage: bool = False) -> None:
        """A crossover strategy: evaluated at each close of its own entry bar. ``manage``: first apply the stop rules
        to its open trades (also when the strategy was switched off meanwhile)."""
        cx = self.s.strategy.crossovers[name]
        if not cx.enabled and not manage:
            return
        rates = await self.gw.call("copy_rates_from_pos", sym, TIMEFRAMES[cx.entry], 1, 1)
        if rates is None or len(rates) == 0:
            return
        last = rates_to_frame(rates).index[-1]
        if not self.tracker.update(sym, f"{name}:{cx.entry}", last):
            return
        actions = await self.manager.manage_symbol(sym, strategy=name) if manage else []
        if not cx.enabled:
            return
        outcome = await self.pipeline.on_bar_close_crossover(sym, name=name)
        if outcome.status == "skipped" and outcome.signal_id is not None:
            self.bus.publish(Event("signal_skipped", f"{sym} {name} signal skipped: {outcome.reason}", "info",
                                   {"symbol": sym, "signal_id": outcome.signal_id, "reason": outcome.reason}))
        log.info("crossover_bar_closed", symbol=sym, strategy=name, bar=str(last), outcome=outcome.status,
                 reason=outcome.reason, manage=actions)

    async def check_kill_switch(self) -> None:
        req = self.panel.take_stop_request() if self.panel else None
        if req:
            r = await self.control.stop_all("mt5_panel", f"MT5 panel: {req[:80]}")
            if r.code in ("in_progress", "already_handled"):
                # Another channel got there first. The panel cannot show a reply, so say so on every channel
                # instead of dropping the request silently.
                log.info("panel_stop_duplicate", code=r.code, message=r.message)
                self.control.audit("mt5_panel", "stop_all", {"reason": req[:80], "result": r.code,
                                                             "message": r.message})
                self.control._publish("info", f"MT5 panel STOP ALL: {r.message}", "mt5_panel", "warning",
                                      change="stop_all_duplicate")
            return
        on = self.state.kill_switch_on
        if on and not self.control.kill_handled:
            self.control.kill_handled = True
            await self.control.stop_all("system", "kill switch engaged")
        elif not on:
            self.control.kill_handled = False

    async def stop_all(self, reason: str, actor: str = "system"):
        """Engage the kill switch, cancel approvals and close every bot position (via the control service)."""
        return await self.control.stop_all(actor, reason)

    async def sync(self) -> None:
        await self.manager.reconcile()
        if await self.manager.sync_closed():  # client loss rules: pause and alert as soon as a trade closes
            await self.pipeline.check_loss_rules()
        for sym in self.s.symbols:  # Forex Factory: lock in profit before high-impact news
            await self.manager.protect_before_news(sym, self.news.calendar)
        self.control.expire_approvals()
        if self.state.pause_expired():  # a timed pause (dashboard "pause for N minutes") is over
            await self.control.resume("system")
        with self.db.session() as s:
            row = s.get(StateKV, "heartbeat")
            val = {"at": datetime.now(UTC).isoformat(), "started": self.started_at.isoformat()}
            if row is None:
                s.add(StateKV(key="heartbeat", value=val))
            else:
                row.value = val

    async def snapshot_equity(self) -> None:
        a = await self.gw.call("account_info")
        if a is not None:
            with self.db.session() as s:
                s.add(EquitySnapshot(balance=a.balance, equity=a.equity))

    async def refresh_news(self) -> None:
        await self.news.refresh_headlines()
        await self.news.refresh_sentiment()

    # Phase 8: panel, jump detector, watchdog ----------------------------------------
    async def _refresh_atr(self, sym: str) -> None:
        df = await self.md.bars(sym, self.s.timeframes.entry, 60)
        if len(df) > self.s.strategy.atr_period:
            self.atr[sym] = float(atr_series(df, self.s.strategy.atr_period).iloc[-1])

    async def refresh_snapshot(self) -> None:
        await self.snapshots.refresh()

    async def write_panel(self) -> None:
        snap = self.snapshots.get()
        if self.panel is None or snap is None:
            return
        self.panel.write_snapshot(snap)

    async def check_jumps(self) -> None:
        now = datetime.now(UTC)
        # Gold reopen quotes after the daily break spike as artefacts (G0): no jump alerts inside the break window.
        quiet = in_daily_break(utc_to_server(now), self.s.risk.session)
        for sym in self.s.symbols:
            tick = await self.gw.call("symbol_info_tick", sym)
            if tick is None or not tick.bid:
                continue
            event = self.jumps.feed(sym, now, float(tick.bid), self.atr.get(sym, 0.0), quiet=quiet)
            if event is not None:
                await self.on_jump(event)

    async def trail_stops(self) -> None:
        """Live trailing stop (``trade_management.live_trail``). Not inside the daily break: gold's reopen quotes spike
        as artefacts there, and a stop pulled up to a false price would close the trade."""
        if in_daily_break(utc_to_server(datetime.now(UTC)), self.s.risk.session):
            return
        for sym in self.s.symbols:
            await self.manager.trail_live(sym)

    async def on_jump(self, ev: JumpEvent) -> None:
        action = self.s.failsafe.on_jump
        await self.notifier.send(f"JUMP ALERT {ev.symbol}: moved {ev.move:+.5g} ({ev.atr_multiple:.1f}x ATR) in "
                                 f"{ev.seconds:.0f}s. Action: {action}.", "critical", kind="jump",
                                 data={"symbol": ev.symbol, "move": ev.move, "atr_multiple": ev.atr_multiple,
                                       "seconds": ev.seconds, "action": action})
        if action == "close_all":
            await self.control.stop_all("failsafe", f"jump on {ev.symbol}")
        elif action == "tighten":
            await self.control.pause_symbol("failsafe", ev.symbol, until=ev.at + timedelta(minutes=60))
            await self.manager.breakeven_if_profitable(ev.symbol)

    async def check_health(self) -> None:
        ti = await self.gw.call("terminal_info")
        connected = bool(ti and ti.connected)
        now = datetime.now(UTC)
        server_now = utc_to_server(now)
        ages = {}
        for sym in self.s.symbols:
            t = await self.gw.call("symbol_info_tick", sym)
            if t is not None and t.time:
                tick_server = datetime.fromtimestamp(t.time, UTC).replace(tzinfo=None)
                ages[sym] = (server_now.replace(tzinfo=None) - tick_server).total_seconds()
        market_open = server_now.weekday() < 5 and not (server_now.weekday() == 0 and server_now.hour < 1)
        h = assess_health(connected, ages, market_open)
        paused_reason = (self.pipeline._kv("paused") or {}).get("reason") or ""
        if not h.ok and not paused_reason.startswith("watchdog"):
            await self.control.pause("watchdog", "watchdog: " + "; ".join(h.problems))
            await self.notifier.send("SYSTEM PROBLEM: " + "; ".join(h.problems) + ". New entries paused; open "
                                     "trades keep their broker-side SL/TP.", "critical", data=no_telegram())
            if self.s.failsafe.on_failure == "close_all" and connected:
                await self.control.stop_all("watchdog", "system failure")
        elif h.ok and self.state.paused and paused_reason.startswith("watchdog"):
            await self.control.resume("watchdog")
            await self.notifier.send("System healthy again: new entries resumed.", data=no_telegram())
