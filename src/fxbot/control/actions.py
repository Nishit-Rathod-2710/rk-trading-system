"""ControlService: every action Telegram, the MT5 panel and the dashboard can take, in one place.

Why one place: the three channels must behave identically, be validated against the same hard limits and be
audited the same way (actor ``telegram:<chat_id>``, ``dashboard:<user>``, ``mt5_panel``, ``system``, ``watchdog``,
``failsafe``). Each action returns an ``ActionResult`` (ok, message, data, code); ``message`` is plain text the
channel shows as is.

Conflicting actions from several channels at once:
  * Stop All runs once: a second request while one runs gets "already in progress", one right after gets
    "already done" (when the kill switch is on and nothing is left to close).
  * Approvals are first answer wins; later answers get "already handled by <actor>".
  * Every close takes a per-ticket lock and re-checks the position, so one ticket never gets two close orders.

Risky actions use the two-step confirm (``request`` then ``confirm`` with the token, see ``control.confirm``).
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import MetaTrader5 as mt5

from fxbot.config import HardLimits, Settings, load_settings
from fxbot.control.audit import audit, channel_of
from fxbot.control.confirm import ConfirmError, ConfirmStore, PendingConfirm
from fxbot.control.manual import manual_levels
from fxbot.control.reads import latest_signals, news_overview, pnl_stats
from fxbot.control.settings import OVERRIDES_FILE, SettingChange, apply_setting, get_value, prepare_setting
from fxbot.core.events import Event, EventBus, json_safe
from fxbot.logging_setup import get_logger
from fxbot.risk.limits import remaining_risk_pct
from fxbot.risk.sizing import lot_ceiling
from fxbot.risk.verification import spread_failure
from fxbot.storage.models import Trade

log = get_logger(__name__)

MODES = ("paper", "semi_auto", "auto")
STOP_ALL_DONE_WINDOW_S = 10  # a Stop All right after another one (other channel) reports "already done"
# choice -> (result label, size factor; None = the card's suggested size, "reject" = reject)
APPROVAL_CHOICES: dict[str, tuple[str, object]] = {
    "full": ("approved", 1.0), "approve": ("approved", None), "half": ("half", 0.5),
    "reject": ("rejected", "reject"), "no": ("rejected", "reject"),
}
# Confirmable action -> method that runs it with the stored payload.
CONFIRM_ACTIONS = {
    "stop_all": "stop_all", "reset_kill_switch": "reset_kill_switch", "set_mode": "set_mode",
    "apply_setting": "apply_setting", "close_position": "close_positions", "close_symbol": "close_positions",
    "close_all": "close_positions", "close_positions": "close_positions", "manual_trade": "manual_trade",
    "test_signal": "test_signal",
}
TEST_THEN = {"paper": "only a PAPER message, no order",
             "semi_auto": "an approval card (order only if you approve)",
             "auto": "a REAL DEMO ORDER placed automatically, if every check passes"}


# Pauses set by the client loss rules (see Pipeline.apply_limit_action), which a manual resume overrides.
LOSS_RULE_PAUSES = ("loss streak", "weekly loss")


@dataclass(frozen=True)
class ActionResult:
    """``code``: ok | partial | confirm_required | paper | already_handled | in_progress | not_found | invalid |
    blocked | conflict | failed | expired | mismatch (lets the web API pick an HTTP status)."""

    ok: bool
    message: str
    data: dict = field(default_factory=dict)
    code: str = "ok"

    def to_dict(self) -> dict:
        return {"ok": self.ok, "code": self.code, "message": self.message, "data": json_safe(self.data)}


def _fail(message: str, code: str = "invalid", **data) -> ActionResult:
    return ActionResult(False, message, data, code)


def _side(p) -> str:
    return "buy" if p.type == mt5.POSITION_TYPE_BUY else "sell"


class ControlService:
    def __init__(self, settings: Settings, db, state, executor, pipeline, manager, bus: EventBus, md=None,
                 limits_loader: Callable[[], HardLimits] | None = None, overrides_path: Path = OVERRIDES_FILE,
                 confirms: ConfirmStore | None = None):
        self.s = settings
        self.db = db
        self.state = state
        self.ex = executor
        self.pipeline = pipeline
        self.manager = manager
        self.bus = bus
        self.md = md if md is not None else getattr(pipeline, "md", None)
        # Hard limits are re-read from disk for each change, so a hand edit applies without a restart.
        self.limits_loader = limits_loader or (lambda: load_settings()[1])
        self.overrides_path = overrides_path
        self.confirms = confirms or ConfirmStore()
        self.kill_handled = state.kill_switch_on  # the orchestrator's kill loop: Stop All already run for it
        self._stop_lock = asyncio.Lock()
        self._stop_actor: str | None = None
        self._last_stop: tuple[float, str] | None = None
        self._ticket_locks: dict[int, asyncio.Lock] = {}
        self.resolved: OrderedDict[str, dict] = OrderedDict()  # approval id -> who answered and how

    @property
    def gw(self):
        return self.ex.gw

    # Shared helpers -------------------------------------------------------------
    def _publish(self, kind: str, text: str, actor: str, level: str = "info", **data) -> None:
        """Control events carry ``origin=control`` so channels that already answered the user (Telegram replies)
        can skip the echo, while the dashboard feed and other channels still see it."""
        self.bus.publish(Event(kind, text, level, {"origin": "control", **data}, actor))

    def audit(self, actor: str, action: str, detail: dict | None = None) -> None:
        audit(self.db, actor, action, detail)

    # Stop All / kill switch ----------------------------------------------------------
    async def stop_all(self, actor: str, reason: str | None = None) -> ActionResult:
        """Engage the kill switch, reject pending approvals and close every position opened by the bot."""
        reason = reason or f"Stop All from {actor}"
        if self._stop_lock.locked():
            return _fail(f"Stop All already in progress (started by {self._stop_actor}).", "in_progress",
                         started_by=self._stop_actor)
        async with self._stop_lock:
            self._stop_actor = actor
            positions = await self.ex.our_positions()
            last = self._last_stop
            if (last and time.monotonic() - last[0] < STOP_ALL_DONE_WINDOW_S and self.state.kill_switch_on
                    and not positions and not self.pipeline.approvals):
                return ActionResult(True, f"Stop All already done by {last[1]}: kill switch is ON, no open "
                                          f"positions.", {"closed": [], "failed": [], "kill_switch": True,
                                                         "done_by": last[1]}, "already_handled")
            if not self.state.kill_switch_on:
                self.state.engage_kill_switch(reason, actor=actor)
            self.kill_handled = True
            for k in list(self.pipeline.approvals):
                await self.resolve_approval("stop_all", k, "reject")
            closed, failed = [], []
            for p in positions:
                res = await self._close(p, reason)
                if res is None or res.ok:
                    closed.append(p.ticket)
                else:
                    failed.append({"ticket": p.ticket, "error": res.message})
            n = len(positions)
            text = (f"STOP ALL ({reason}): closed {len(closed)} of {n} positions. New trades blocked until the kill "
                    f"switch is reset." + (f" FAILED: {'; '.join(f['error'] for f in failed)}" if failed else ""))
            self._publish("status_changed", text, actor, "critical", change="stop_all", closed=closed,
                          failed=failed, kill_switch=True)
            self.audit(actor, "stop_all", {"reason": reason, "closed": closed, "failed": failed})
            self._last_stop = (time.monotonic(), actor)
        return ActionResult(not failed, f"Stop All done: {len(closed)} of {n} positions closed, kill switch ON.",
                            {"closed": closed, "failed": failed, "kill_switch": True},
                            "ok" if not failed else "partial")

    async def reset_kill_switch(self, actor: str) -> ActionResult:
        was_on = self.state.kill_switch_on
        self.state.reset_kill_switch(actor=actor)  # RunState writes the audit row
        self._publish("status_changed", f"Kill switch reset by {actor}. New trades allowed again.", actor,
                      change="kill_switch", kill_switch=False, was_on=was_on)
        return ActionResult(True, "Kill switch reset. New trades allowed again.", {"kill_switch": False,
                                                                                    "was_on": was_on})

    # Pause / mode ----------------------------------------------------------------------
    async def pause(self, actor: str, reason: str | None = None, minutes: float | None = None) -> ActionResult:
        """``minutes``: auto resume after this long (the orchestrator's sync loop resumes it); None = until
        resumed."""
        reason = reason or f"paused by {actor}"
        until = datetime.now(UTC) + timedelta(minutes=minutes) if minutes else None
        self.state.pause(reason, actor=actor, until=until)  # RunState writes the audit row
        when = f" until {until:%H:%M} UTC" if until else ""
        self._publish("status_changed", f"Paused by {actor}{when}: no new entries ({reason}).", actor,
                      change="pause", paused=True, reason=reason, until=until)
        return ActionResult(True, f"Paused{when}: no new entries. Open trades are still managed.",
                            {"paused": True, "paused_reason": reason, "paused_until": until})

    async def resume(self, actor: str) -> ActionResult:
        reason = self.state.paused_reason or ""
        if actor not in ("system", "watchdog") and reason.startswith(LOSS_RULE_PAUSES) and self.pipeline is not None:
            # A person overrides a loss-rule pause: earlier losses no longer count, so it does not pause again.
            self.pipeline.reset_loss_rules(actor)
        self.state.resume(actor=actor)
        self._publish("status_changed", f"Resumed by {actor}: new entries allowed.", actor, change="resume",
                      paused=False)
        msg = "Resumed: new entries allowed (kill switch must be off)."
        return ActionResult(True, msg, {"paused": False, "kill_switch": self.state.kill_switch_on})

    async def pause_symbol(self, actor: str, symbol: str, minutes: float = 60,
                           until: datetime | None = None) -> ActionResult:
        until = until or datetime.now(UTC) + timedelta(minutes=minutes)
        self.state.pause_symbol(symbol, until, actor=actor)
        self._publish("status_changed", f"{symbol} paused until {until:%H:%M} UTC by {actor}.", actor,
                      change="symbol_pause", symbol=symbol, until=until)
        return ActionResult(True, f"{symbol} paused until {until:%H:%M} UTC.", {"symbol": symbol, "until": until})

    async def set_mode(self, actor: str, mode: str) -> ActionResult:
        if mode not in MODES:
            return _fail(f"Unknown mode {mode!r}. Use paper, semi_auto or auto.")
        old = self.s.mode
        self.s.mode = mode
        self.audit(actor, "set_mode", {"old": old, "new": mode})
        self._publish("status_changed", f"Mode {old} -> {mode} (by {actor})", actor, change="mode", old=old, new=mode)
        return ActionResult(True, f"Mode {old} -> {mode}", {"old": old, "mode": mode})

    # Settings ----------------------------------------------------------------------------
    def _prepare(self, key: str, value) -> SettingChange:
        return prepare_setting(self.s, self.limits_loader(), key, str(value))

    async def preview_setting(self, actor: str, key: str, value) -> ActionResult:
        """Validate only (type, range, hard limits); nothing changes."""
        try:
            c = self._prepare(key, value)
        except ValueError as err:
            return _fail(str(err), key=key)
        return ActionResult(True, f"{c.key}: {c.old} -> {c.new}", {"key": c.key, "old": c.old, "new": c.new})

    async def apply_setting(self, actor: str, key: str, value, expect_old=None) -> ActionResult:
        """``expect_old``: the value shown in the preview; if another channel changed it since, refuse."""
        try:
            c = self._prepare(key, value)
        except ValueError as err:
            return _fail(str(err), key=key)
        if expect_old is not None and c.old != expect_old:
            return _fail(f"{key} changed to {c.old} since the preview; nothing done.", "conflict", key=key,
                         current=c.old)
        apply_setting(self.s, c, self.overrides_path)
        self.audit(actor, "set_setting", {"key": c.key, "old": c.old, "new": c.new})
        self._publish("status_changed", f"Setting {c.key}: {c.old} -> {c.new} (by {actor})", actor,
                      change="setting", key=c.key, old=c.old, new=c.new)
        return ActionResult(True, f"{c.key}: {c.old} -> {c.new} (saved)", {"key": c.key, "old": c.old, "new": c.new})

    # Closing ------------------------------------------------------------------------------
    async def _close(self, p, reason: str, pending_reason: str | None = None):
        """Close one position under its ticket lock. Returns None when it was already closed meanwhile."""
        lock = self._ticket_locks.setdefault(p.ticket, asyncio.Lock())
        async with lock:
            current = next((q for q in await self.ex.our_positions() if q.ticket == p.ticket), None)
            if current is None:
                return None
            spec = await self.pipeline.spec(current.symbol)
            res = await self.ex.close_position(current.ticket, current.symbol, _side(current), current.volume, spec,
                                               reason)
            if res.ok and pending_reason:
                self.manager._set_pending_reason(current.ticket, pending_reason)
        return res

    async def close_positions(self, actor: str, tickets: list[int], reason: str = "manual") -> ActionResult:
        open_now = {p.ticket: p for p in await self.ex.our_positions()}
        done, gone, failed = [], [], []
        for t in tickets:
            p = open_now.get(int(t))
            res = None if p is None else await self._close(p, reason, pending_reason="manual")
            if res is None:
                gone.append(int(t))
            elif res.ok:
                done.append(int(t))
            else:
                failed.append({"ticket": int(t), "error": res.message})
        self.audit(actor, "close_position", {"tickets": list(tickets), "closed": done, "already_closed": gone,
                                             "failed": failed})
        msg = f"Closed {len(done)} of {len(tickets)}."
        if gone:
            msg += " Already closed: " + ", ".join(f"#{t}" for t in gone) + "."
        if done:
            self._publish("info", f"Close requested by {actor}: " + ", ".join(f"#{t}" for t in done), actor,
                          change="close", tickets=done)
        code = "ok" if len(done) == len(tickets) else ("not_found" if not done and not failed else "partial")
        return ActionResult(len(done) == len(tickets), msg, {"closed": done, "already_closed": gone,
                                                              "failed": failed}, code)

    async def close_position(self, actor: str, ticket: int) -> ActionResult:
        return await self.close_positions(actor, [int(ticket)])

    async def close_symbol(self, actor: str, symbol: str) -> ActionResult:
        tickets = [p.ticket for p in await self.ex.our_positions() if p.symbol == symbol.upper()]
        if not tickets:
            return _fail(f"No open position matches {symbol}.", "not_found")
        return await self.close_positions(actor, tickets)

    async def close_all(self, actor: str) -> ActionResult:
        """Close every bot position without touching the kill switch (that is Stop All)."""
        tickets = [p.ticket for p in await self.ex.our_positions()]
        if not tickets:
            return _fail("No open positions.", "not_found")
        return await self.close_positions(actor, tickets)

    # Approvals ----------------------------------------------------------------------------
    async def resolve_approval(self, actor: str, approval_id: str, choice: str) -> ActionResult:
        """First answer wins. The claim (check + record) has no await in between, so on one event loop two
        channels can never both pass it."""
        picked = APPROVAL_CHOICES.get((choice or "").lower())
        if picked is None:
            return _fail("Choice must be approve, half or reject.")
        result, factor = picked
        prev = self.resolved.get(approval_id)
        if prev is not None:
            return _fail(f"Already handled by {prev['resolved_by']} ({prev['result']}).", "already_handled", **prev)
        if approval_id not in self.pipeline.approvals:
            return _fail("Already handled or expired.", "not_found")
        info = {"resolved_by": actor, "result": result, "at": datetime.now(UTC).isoformat()}
        self._remember(approval_id, info)
        reject = factor == "reject"
        out = await self.pipeline.resolve_approval(approval_id, approve=not reject,
                                                   factor=None if reject else factor, actor=actor)
        if out is None:
            return _fail("Already handled or expired.", "not_found")
        info.update(status=out.status, reason=out.reason, ticket=out.ticket, signal_id=out.signal_id)
        self.audit(actor, "approval", {"id": approval_id, **info})
        self._publish("approval_resolved", f"Approval {approval_id} {result} by {actor}: {out.status}: {out.reason}",
                      actor, approval_id=approval_id, **info)
        return ActionResult(True, f"{out.status}: {out.reason}", {"approval_id": approval_id, **info})

    def _remember(self, approval_id: str, info: dict) -> None:
        self.resolved[approval_id] = info
        while len(self.resolved) > 500:
            self.resolved.popitem(last=False)

    def expire_approvals(self, now: datetime | None = None) -> list[str]:
        gone = self.pipeline.expire_approvals(now)
        for k in gone:
            info = {"resolved_by": "system", "result": "expired", "at": datetime.now(UTC).isoformat()}
            self._remember(k, info)
            self._publish("approval_resolved", f"Approval {k} expired", "system", approval_id=k, **info)
        return gone

    def pending_approvals(self) -> list[dict]:
        return [{**pa.card.to_dict(), "signal_id": pa.signal_id} for pa in self.pipeline.approvals.values()]

    # Manual trades ----------------------------------------------------------------------------
    async def preview_manual_trade(self, actor: str, symbol: str, direction: str, risk_pct: float | None = None,
                                   lots: float | None = None) -> ActionResult:
        """All checks of a manual trade and its plan (SL beyond the last swing, at least 1.5 ATR, TP 2R).
        ``code="paper"`` in paper mode: the plan is shown but no order can be sent."""
        s, symbol = self.s, symbol.upper()
        if direction not in ("buy", "sell"):
            return _fail("Direction must be buy or sell.")
        if risk_pct is not None and lots is not None:
            return _fail("Give either a risk % or a lot size, not both.")
        if lots is None:
            risk_pct = s.risk.risk_per_trade_pct if risk_pct is None else float(risk_pct)
            if risk_pct <= 0 or risk_pct > s.risk.risk_per_trade_pct:
                return _fail(f"Risk must be above 0 and at most {s.risk.risk_per_trade_pct}% "
                             f"(risk.risk_per_trade_pct).")
        ok, why = self.state.can_open_new_trades(symbol)
        if not ok:
            return _fail(f"Blocked: {why}", "blocked")
        spec = await self.pipeline.spec(symbol)
        acct = await self.pipeline.account_state(datetime.now(UTC))
        tick = await self.gw.call("symbol_info_tick", symbol)
        if tick is None:
            return _fail(f"No price for {symbol}.", "blocked")
        price = tick.ask if direction == "buy" else tick.bid
        bars = await self.md.bars(symbol, s.timeframes.entry, 300)
        plan = manual_levels(bars, direction, price, s)
        if plan is None:
            return _fail("Could not compute SL/TP (ATR not ready).", "blocked")
        lim = self.pipeline.check_limits(acct, symbol, direction, price, plan.atr, manual=True)
        if not lim.ok:
            return _fail(f"Blocked by risk limits: {lim.reason}", "blocked")
        bad_spread = spread_failure(tick.ask - tick.bid, plan.atr, s.risk, spec.point)
        if bad_spread:
            return _fail(f"Blocked: {bad_spread}.", "blocked")
        budget = remaining_risk_pct(acct, s.risk)
        if lots is None:
            size = await self.ex.size(symbol, direction, price, plan.sl, spec, acct.equity,
                                      risk_pct / s.risk.risk_per_trade_pct, budget, manual=True)
            if size.lots <= 0:
                return _fail(f"Size 0: {size.reason}", "blocked")
            lots_, risk_amount = size.lots, size.risk_amount
        else:
            lots_ = round(round(float(lots) / spec.volume_step) * spec.volume_step, 8)
            if lots_ < spec.volume_min or lots_ > spec.volume_max:
                return _fail(f"Lots must be between {spec.volume_min} and {spec.volume_max} "
                             f"(step {spec.volume_step}).")
            cap_lots = lot_ceiling(acct.equity, s.risk.max_lots_per_1000_equity, s.risk.manual_lot_cap)
            if cap_lots is not None and lots_ > cap_lots + 1e-9:
                return _fail(f"{lots_} lots is above the {cap_lots:.2f} lot cap for manual trades "
                             f"(risk.manual_max_lots and risk.max_lots_per_1000_equity).", "blocked")
            risk_amount = round(await self.ex.loss_per_lot(symbol, direction, price, plan.sl) * lots_, 2)
            risk_pct = round(risk_amount / acct.equity * 100, 3) if acct.equity else 0.0
            cap = min(s.risk.risk_per_trade_pct, budget)
            if risk_pct > cap + 1e-9:
                return _fail(f"{lots_} lots would risk {risk_pct:.2f}% of equity, above the {cap:.2f}% allowed "
                             f"(risk per trade and open-risk budget).", "blocked")
        data = {"symbol": symbol, "direction": direction, "lots": lots_, "entry": price, "sl": plan.sl, "tp": plan.tp,
                "risk_amount": risk_amount, "risk_pct": risk_pct, "reward_risk": 2.0, "mode": s.mode}
        if s.mode == "paper":  # paper mode never sends orders, manual ones included
            return ActionResult(True, f"PAPER mode, no order sent. Would {direction.upper()} {symbol} {lots_} lots @ "
                                      f"~{price:.5g}, SL {plan.sl:.5g}, TP {plan.tp:.5g}, risk ${risk_amount:,.0f}.",
                                {"plan": data, "paper": True}, "paper")
        return ActionResult(True, f"Manual {direction.upper()} {symbol} {lots_} lots @ ~{price:.5g}, SL {plan.sl:.5g}, "
                                  f"TP {plan.tp:.5g} (2R), risk ${risk_amount:,.0f} ({risk_pct}%)", {"plan": data})

    async def manual_trade(self, actor: str, plan: dict) -> ActionResult:
        """Send the previewed plan (the levels the user confirmed)."""
        if self.s.mode == "paper":
            return _fail("PAPER mode, no order sent.", "blocked")
        sym, d = plan["symbol"], plan["direction"]
        spec = await self.pipeline.spec(sym)
        res = await self.ex.open_market(sym, d, plan["lots"], plan["sl"], plan["tp"], spec, "fxbot manual")
        if not res.ok:
            self.audit(actor, "manual_trade", {"symbol": sym, "direction": d, "lots": plan["lots"],
                                               "error": res.message})
            return _fail(f"FAILED: {res.message}", "failed")
        with self.db.session() as s:
            s.add(Trade(ticket=res.ticket, symbol=sym, direction=d, volume=res.volume or plan["lots"],
                        entry_price=res.price or plan["entry"], sl=plan["sl"], tp=plan["tp"],
                        initial_risk=plan["risk_amount"], source="manual", sl_history=[],
                        account_login=self.ex.login, strategy="manual"))
        self.audit(actor, "manual_trade", {"symbol": sym, "direction": d, "lots": plan["lots"]})
        self._publish("trade_opened", f"MANUAL {sym} {d.upper()} {res.volume} lots @ {res.price} (#{res.ticket}) "
                                      f"by {actor}", actor, ticket=res.ticket, symbol=sym, direction=d,
                      lots=res.volume, price=res.price, sl=plan["sl"], tp=plan["tp"], source="manual")
        return ActionResult(True, f"Opened #{res.ticket} {sym} {d} {res.volume} @ {res.price}",
                            {"ticket": res.ticket, "lots": res.volume, "entry": res.price})

    # Test signal (demo only) ------------------------------------------------------------------
    async def test_signal(self, actor: str, symbol: str, direction: str, noai: bool = False) -> ActionResult:
        out = await self.pipeline.test_signal(symbol.upper(), direction, skip_ai=noai)
        self.audit(actor, "test_signal", {"symbol": symbol, "direction": direction, "noai": noai,
                                          "outcome": out.status, "reason": out.reason})
        labels = {"opened": f"OPENED #{out.ticket} (details in the next message)",
                  "approval": "approval card sent (see next message)", "paper": "paper trade recorded"}
        data = {"status": out.status, "reason": out.reason, "signal_id": out.signal_id, "ticket": out.ticket,
                "approval_id": out.details.get("approval_id")}
        return ActionResult(out.status in labels, f"Test signal result: {out.status}, "
                                                  f"{labels.get(out.status, out.reason)}", data,
                            "ok" if out.status in labels else "blocked")

    # Two-step confirm -------------------------------------------------------------------------
    async def request(self, action: str, actor: str, bind: dict | None = None, **args) -> ActionResult:
        """Step 1: validate and describe the action, return a confirm token (``data.confirm_token``). Nothing runs.
        Failures come back as a normal failed result (nothing to confirm). ``bind``: extra values the token is
        bound to besides the arguments (the dashboard's browser session); ``confirm`` must repeat them in
        ``args``."""
        if action not in CONFIRM_ACTIONS:
            return _fail(f"{action} does not need or support a confirm.")
        built = await getattr(self, f"_req_{action}")(actor, **args)
        if isinstance(built, ActionResult):
            return built
        summary, details, payload = built
        pc = self.confirms.create(action, {**args, **(bind or {})}, actor, summary, details, payload)
        expires_in = pc.expires_in(self.confirms.clock())
        return ActionResult(True, summary, {"confirm_token": pc.token, "expires_in": expires_in,
                                            "summary": summary, "details": details}, "confirm_required")

    async def confirm(self, token: str, actor: str, action: str | None = None,
                      args: dict | None = None) -> ActionResult:
        """Step 2: run the action the token was issued for (single use, same actor, within its lifetime)."""
        try:
            pc = self.confirms.take(token, actor, action, args)
        except ConfirmError as err:
            return _fail(str(err), err.code)
        return await self.run_confirmed(pc)

    async def run_confirmed(self, pc: PendingConfirm) -> ActionResult:
        """Run an already taken confirm (Telegram takes the token first so it can show "Working" meanwhile)."""
        return await getattr(self, CONFIRM_ACTIONS[pc.action])(pc.actor, **pc.payload)

    def cancel(self, token: str, actor: str) -> bool:
        return self.confirms.discard(token, actor) is not None

    async def _floating(self, tickets: list[int] | None = None) -> tuple[list, float]:
        ps = [p for p in await self.ex.our_positions() if tickets is None or p.ticket in tickets]
        return ps, round(sum(float(p.profit) for p in ps), 2)

    async def _req_stop_all(self, actor: str, reason: str | None = None):
        ps, pnl = await self._floating()
        return (f"STOP ALL: close all {len(ps)} bot positions (floating P/L {pnl:+,.2f}) and turn ON the kill switch.",
                {"positions": len(ps), "floating_pnl": pnl, "typed_confirm": "STOP"}, {"reason": reason})

    async def _req_reset_kill_switch(self, actor: str):
        return ("Reset the kill switch and allow new trades?",
                {"kill_switch": self.state.kill_switch_on, "kill_reason": self.state.kill_reason}, {})

    async def _req_set_mode(self, actor: str, mode: str):
        if mode not in MODES:
            return _fail(f"Unknown mode {mode!r}. Use paper, semi_auto or auto.")
        a = await self.gw.call("account_info")
        account = "DEMO" if a is not None and a.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO else "LIVE"
        summary = ("Switch to AUTO: trades will be placed without asking you?" if mode == "auto"
                   else f"Switch mode {self.s.mode} -> {mode}?")
        return summary, {"old": self.s.mode, "new": mode, "account": account,
                         "double_confirm": mode == "auto" and account == "LIVE"}, {"mode": mode}

    async def _req_apply_setting(self, actor: str, key: str, value):
        try:
            c = self._prepare(key, value)
        except ValueError as err:
            return _fail(str(err), key=key)
        return (f"Change {c.key} from {c.old} to {c.new}?", {"key": c.key, "old": c.old, "new": c.new},
                {"key": c.key, "value": c.new, "expect_old": c.old})

    async def _req_close_positions(self, actor: str, tickets: list[int]):
        ps, pnl = await self._floating([int(t) for t in tickets])
        if not ps:
            return _fail("No open position matches.", "not_found")
        return ("Close: " + ", ".join(f"#{p.ticket} {p.symbol}" for p in ps) + "?",
                {"tickets": [p.ticket for p in ps], "positions": len(ps), "floating_pnl": pnl,
                 "items": [{"ticket": p.ticket, "symbol": p.symbol, "side": _side(p), "volume": p.volume,
                            "profit": p.profit} for p in ps]},
                {"tickets": [p.ticket for p in ps]})

    async def _req_close_position(self, actor: str, ticket: int):
        return await self._req_close_positions(actor, [int(ticket)])

    async def _req_close_symbol(self, actor: str, symbol: str):
        return await self._req_close_positions(
            actor, [p.ticket for p in await self.ex.our_positions() if p.symbol == symbol.upper()])

    async def _req_close_all(self, actor: str):
        return await self._req_close_positions(actor, [p.ticket for p in await self.ex.our_positions()])

    async def _req_manual_trade(self, actor: str, symbol: str, direction: str, risk_pct: float | None = None,
                                lots: float | None = None):
        r = await self.preview_manual_trade(actor, symbol, direction, risk_pct, lots)
        if not r.ok or r.code == "paper":
            return r
        return r.message, r.data["plan"], {"plan": r.data["plan"]}

    async def _req_test_signal(self, actor: str, symbol: str, direction: str, noai: bool = False):
        if direction not in ("buy", "sell"):
            return _fail("Direction must be buy or sell.")
        a = await self.gw.call("account_info")
        demo = a is not None and a.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO
        then = TEST_THEN.get(self.s.mode, self.s.mode)
        return (f"Send a TEST {direction.upper()} {symbol.upper()} signal through the pipeline? Mode is {self.s.mode}, "
                f"so the result is {then}." + (" Jev AI gate bypassed (noai)." if noai else ""),
                {"side": direction, "symbol": symbol.upper(), "noai": noai, "mode": self.s.mode, "then": then,
                 "demo": demo},
                {"symbol": symbol.upper(), "direction": direction, "noai": noai})

    # Read helpers -----------------------------------------------------------------------------
    def pnl(self, period: str = "today") -> dict:
        return pnl_stats(self.db, period)

    def signals(self, n: int = 8) -> list[dict]:
        return latest_signals(self.db, n)

    def news(self, news_service, hours: int = 48) -> dict:
        return news_overview(news_service, hours=hours)

    def setting_value(self, key: str):
        return get_value(self.s, key)

    @staticmethod
    def channel(actor: str) -> str:
        return channel_of(actor)
