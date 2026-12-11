"""Phase G3: event bus, confirm tokens, ControlService (locks, first answer wins, audit) and the status snapshot."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import MetaTrader5 as mt5
import pytest
from fake_mt5 import FakeGateway
from test_live import FakeJev, make_pipeline
from test_live import env as env  # noqa: F401  (fixture)

from fxbot.config import load_settings
from fxbot.control.actions import ControlService
from fxbot.control.confirm import ConfirmError, ConfirmStore
from fxbot.core.events import Event, EventBus, run_subscriber
from fxbot.core.notifier import BusNotifier, should_announce
from fxbot.core.snapshot_service import SnapshotService
from fxbot.dashboard.status_writer import PanelBridge
from fxbot.mt5.market_data import SymbolSpec
from fxbot.storage.models import AuditLog, Trade
from fxbot.trading.live_manager import LiveManager


# Event bus ---------------------------------------------------------------------------
async def test_bus_fans_out_to_every_subscriber_in_order():
    bus = EventBus()
    a, b = bus.subscribe("a"), bus.subscribe("b")
    got_a, got_b = [], []
    ta = asyncio.create_task(run_subscriber(a, lambda ev: _append(got_a, ev)))
    tb = asyncio.create_task(run_subscriber(b, lambda ev: _append(got_b, ev)))
    for i in range(5):
        bus.emit("info", f"m{i}", data_i=i)
    await asyncio.wait_for(asyncio.gather(a.join(), b.join()), 1)
    assert [e.text for e in got_a] == [e.text for e in got_b] == [f"m{i}" for i in range(5)]
    assert [e.id for e in got_a] == [1, 2, 3, 4, 5]
    json.dumps([e.to_dict() for e in got_a])
    ta.cancel()
    tb.cancel()


async def _append(out: list, ev: Event) -> None:
    out.append(ev)


async def test_slow_subscriber_never_blocks_publish_or_others():
    bus = EventBus()
    slow = bus.subscribe("slow", maxsize=3)  # never consumed
    fast = bus.subscribe("fast")
    seen: list[Event] = []
    task = asyncio.create_task(run_subscriber(fast, lambda ev: _append(seen, ev)))
    for i in range(10):
        bus.emit("info", f"m{i}")  # synchronous, returns at once even though "slow" is full
    await asyncio.wait_for(fast.join(), 1)
    assert len(seen) == 10
    assert slow.dropped == 7 and slow.queue.qsize() == 3
    assert [slow.queue.get_nowait().id for _ in range(3)] == [8, 9, 10]  # oldest dropped, newest kept
    task.cancel()


async def test_failing_handler_does_not_stop_subscriber():
    bus = EventBus()
    sub = bus.subscribe("x")
    seen = []

    async def handler(ev):
        if ev.text == "bad":
            raise RuntimeError("boom")
        seen.append(ev.text)

    task = asyncio.create_task(run_subscriber(sub, handler))
    for t in ("a", "bad", "b"):
        bus.emit("info", t)
    await asyncio.wait_for(sub.join(), 1)
    assert seen == ["a", "b"]
    task.cancel()


def test_ring_buffer_and_replay():
    bus = EventBus(history=5)
    for i in range(8):
        bus.emit("info", f"m{i}")
    assert [e.id for e in bus.history()] == [4, 5, 6, 7, 8]
    assert [e.id for e in bus.history(after_id=6)] == [7, 8]
    assert [e.id for e in bus.history(limit=2)] == [7, 8]
    late = bus.subscribe("late", replay=True)
    assert late.queue.qsize() == 5 and bus.last_id == 8


async def test_bus_notifier_keeps_old_interface():
    bus = EventBus()
    n = BusNotifier(bus)
    await n.send("Order FAILED", "error")
    await n.send("CLOSED XAUUSD", kind="trade_closed", data={"ticket": 5})
    evs = bus.history()
    assert [(e.kind, e.level) for e in evs] == [("error", "error"), ("trade_closed", "info")]
    assert evs[1].data["ticket"] == 5 and n.messages == [("error", "Order FAILED"), ("info", "CLOSED XAUUSD")]


def test_announce_rules_keep_telegram_unchanged():
    ctl = {"origin": "control"}
    assert should_announce(Event("trade_opened", "OPENED"))
    assert not should_announce(Event("signal_skipped", "x"))
    assert not should_announce(Event("status_changed", "Paused", "info", ctl, "telegram:1"))  # user got a reply
    assert not should_announce(Event("status_changed", "Paused", "info", ctl, "watchdog"))  # own alert exists
    assert should_announce(Event("status_changed", "Paused", "info", ctl, "dashboard:local"))
    assert should_announce(Event("status_changed", "STOP ALL", "critical", ctl, "telegram:1"))


# Confirm tokens ------------------------------------------------------------------------
def test_confirm_token_single_use_bound_and_expiring():
    now = [0.0]
    store = ConfirmStore(ttl=60, clock=lambda: now[0])
    pc = store.create("close_position", {"ticket": 7}, "dashboard:local", "Close #7?", payload={"tickets": [7]})
    with pytest.raises(ConfirmError) as err:
        store.take(pc.token, "telegram:1")
    assert err.value.code == "mismatch"
    with pytest.raises(ConfirmError, match="different action"):
        store.take(pc.token, "dashboard:local", action="close_all")
    with pytest.raises(ConfirmError, match="different action"):
        store.take(pc.token, "dashboard:local", action="close_position", args={"ticket": 8})
    taken = store.take(pc.token, "dashboard:local", action="close_position", args={"ticket": 7})  # not burnt above
    assert taken.payload == {"tickets": [7]}
    with pytest.raises(ConfirmError) as err:
        store.take(pc.token, "dashboard:local")  # single use
    assert err.value.code == "expired"
    pc2 = store.create("stop_all", {}, "telegram:1", "Stop?")
    now[0] = 61
    with pytest.raises(ConfirmError, match="Expired"):
        store.take(pc2.token, "telegram:1")
    pc3 = store.create("stop_all", {}, "telegram:1", "Stop?")
    assert store.discard(pc3.token, "telegram:2") is None and store.discard(pc3.token, "telegram:1") is not None


# Control service --------------------------------------------------------------------------
class YieldingGateway(FakeGateway):
    """Like the real gateway, every MT5 call yields to the event loop, so concurrent actions interleave."""

    async def call(self, fn, *args, **kwargs):
        await asyncio.sleep(0)
        return getattr(self, fn)(*args, **kwargs)


@pytest.fixture
def yenv(env):  # noqa: F811
    gw, db, state = env
    y = YieldingGateway(symbols=gw.symbols)
    y.frames, y.ticks = gw.frames, gw.ticks
    return y, db, state


def make_control(env, tmp_path, mode="auto", jev=None):
    p, notifier = make_pipeline(env, mode, jev or FakeJev())
    gw, db, state = env
    bus = EventBus()
    manager = LiveManager(p.s, db, p.md, p.ex, notifier, p.spec)
    ctl = ControlService(p.s, db, state, p.ex, p, manager, bus, limits_loader=lambda: load_settings()[1],
                         overrides_path=tmp_path / "ov.json")
    return ctl, p, bus


async def open_positions(ctl, n):
    spec = SymbolSpec.from_info(ctl.gw.symbols["EURUSD"])
    for _ in range(n):
        assert (await ctl.ex.open_market("EURUSD", "buy", 0.1, 1.0, 1.5, spec, "t")).ok
    return [p.ticket for p in ctl.gw.positions]


def close_orders(gw) -> list[int]:
    return [r["position"] for r in gw.sent if r.get("action") == mt5.TRADE_ACTION_DEAL and "position" in r]


async def test_concurrent_stop_all_closes_each_position_once(yenv, tmp_path):
    ctl, _, bus = make_control(yenv, tmp_path)
    tickets = await open_positions(ctl, 3)
    res = await asyncio.gather(ctl.stop_all("telegram:111", "Telegram /stopall"),
                               ctl.stop_all("dashboard:local"), ctl.stop_all("mt5_panel", "MT5 panel"))
    gw = yenv[0]
    assert sorted(close_orders(gw)) == sorted(tickets) and gw.positions == []
    assert [r.code for r in res] == ["ok", "in_progress", "in_progress"]
    assert res[0].message == "Stop All done: 3 of 3 positions closed, kill switch ON."
    assert "telegram:111" in res[1].message and ctl.state.kill_switch_on
    again = await ctl.stop_all("dashboard:local")  # right after, from another channel
    assert again.code == "already_handled" and "already done by telegram:111" in again.message
    assert len(close_orders(gw)) == 3
    stop_events = [e for e in bus.history() if e.data.get("change") == "stop_all"]
    assert len(stop_events) == 1 and stop_events[0].level == "critical" and should_announce(stop_events[0])
    assert stop_events[0].text.startswith("STOP ALL (Telegram /stopall): closed 3 of 3 positions.")


async def test_double_close_of_one_ticket_sends_one_order(yenv, tmp_path):
    ctl, _, _ = make_control(yenv, tmp_path)
    (ticket,) = await open_positions(ctl, 1)
    a, b = await asyncio.gather(ctl.close_position("telegram:111", ticket), ctl.close_position("dashboard:x", ticket))
    assert close_orders(yenv[0]) == [ticket]
    assert sorted([a.code, b.code]) == ["not_found", "ok"]
    assert "Already closed" in (a if a.code == "not_found" else b).message


async def test_approval_first_answer_wins_across_channels(env, tmp_path):  # noqa: F811
    ctl, p, bus = make_control(env, tmp_path, mode="semi_auto")
    out = await p.on_bar_close("EURUSD", datetime(2026, 1, 6, 10, 0, tzinfo=UTC))
    assert out.status == "approval"
    aid = out.details["approval_id"]
    p.approvals[aid].card.expires_at = datetime.now(UTC) + timedelta(minutes=5)
    first, second = await asyncio.gather(ctl.resolve_approval("dashboard:local", aid, "approve"),
                                         ctl.resolve_approval("telegram:111", aid, "full"))
    assert first.data["resolved_by"] == "dashboard:local"
    assert second.code == "already_handled" and second.message.startswith("Already handled by dashboard:local")
    late = await ctl.resolve_approval("mt5_panel", aid, "reject")
    assert late.code == "already_handled"
    opens = [r for r in env[0].sent if "position" not in r and r.get("action") == mt5.TRADE_ACTION_DEAL]
    assert len(opens) <= 1
    resolved = [e for e in bus.history() if e.kind == "approval_resolved"]
    assert len(resolved) == 1 and resolved[0].actor == "dashboard:local"
    assert (await ctl.resolve_approval("telegram:111", "nope", "full")).message == "Already handled or expired."


async def test_telegram_card_updates_when_answered_elsewhere(tmp_path):
    from fxbot.config import Secrets
    from fxbot.telegram.bot import TelegramNotifier

    s, _ = load_settings()
    bot = TelegramNotifier(s.model_copy(deep=True), Secrets(telegram_bot_token="123456:TEST",
                                                            telegram_allowed_chat_ids="111"))
    fake_bot = SimpleNamespace(edit_message_reply_markup=AsyncMock(), send_message=AsyncMock())
    bot.app = SimpleNamespace(bot=fake_bot)
    bot._approval_msgs["ab12"] = [(111, 42)]
    data = {"origin": "control", "approval_id": "ab12", "result": "approved", "status": "opened", "reason": "ok"}
    await bot.on_event(Event("approval_resolved", "x", "info", data, "telegram:111"))  # own channel: no change
    fake_bot.edit_message_reply_markup.assert_not_called()
    await bot.on_event(Event("approval_resolved", "x", "info", data, "dashboard:local"))
    fake_bot.edit_message_reply_markup.assert_called_once_with(111, 42, reply_markup=None)
    assert "Already handled by dashboard:local" in fake_bot.send_message.call_args.args[1]


async def test_confirm_flow_through_control(env, tmp_path):  # noqa: F811
    ctl, _, _ = make_control(env, tmp_path)
    await open_positions(ctl, 2)
    r = await ctl.request("stop_all", "dashboard:local", reason="test")
    assert r.code == "confirm_required" and r.data["details"]["positions"] == 2
    token = r.data["confirm_token"]
    assert (await ctl.confirm(token, "telegram:111")).code == "mismatch"
    assert (await ctl.confirm(token, "dashboard:local", "close_all", {})).code == "mismatch"
    done = await ctl.confirm(token, "dashboard:local", "stop_all", {"reason": "test"})
    assert done.ok and done.data["closed"] and env[0].positions == []
    assert (await ctl.confirm(token, "dashboard:local")).code == "expired"
    bad = await ctl.request("apply_setting", "dashboard:local", key="risk.risk_per_trade_pct", value="12")
    assert not bad.ok and "hard limits" in bad.message
    ok = await ctl.request("apply_setting", "dashboard:local", key="risk.risk_per_trade_pct", value="0.5")
    applied = await ctl.confirm(ok.data["confirm_token"], "dashboard:local")
    assert applied.message == "risk.risk_per_trade_pct: 1.0 -> 0.5 (saved)" and ctl.s.risk.risk_per_trade_pct == 0.5


async def test_audit_records_actor_per_channel(env, tmp_path):  # noqa: F811
    ctl, _, _ = make_control(env, tmp_path)
    await open_positions(ctl, 1)
    assert (await ctl.pause("telegram:111", "Telegram /pause")).message.startswith("Paused")
    assert (await ctl.set_mode("dashboard:local", "semi_auto")).message == "Mode auto -> semi_auto"
    await ctl.stop_all("mt5_panel", "MT5 panel: STOP")
    await ctl.resume("watchdog")
    with env[1].session() as s:
        rows = {(r.actor, r.action) for r in s.query(AuditLog).all()}
    assert {("telegram:111", "pause"), ("dashboard:local", "set_mode"), ("mt5_panel", "stop_all"),
            ("mt5_panel", "kill_switch_on"), ("watchdog", "resume")} <= rows


# Status snapshot ------------------------------------------------------------------------
async def test_snapshot_matches_fake_mt5_and_is_json_safe(env, tmp_path):  # noqa: F811
    ctl, p, _ = make_control(env, tmp_path)
    gw, db, state = env
    (ticket,) = await open_positions(ctl, 1)
    with db.session() as s:
        s.add(Trade(ticket=ticket, symbol="EURUSD", direction="buy", volume=0.1, entry_price=1.1, sl=1.0, tp=1.5,
                    initial_risk=500.0, source="auto", sl_history=[]))
    gw.positions[0].profit = 125.0
    state.pause_symbol("EURUSD", datetime.now(UTC) + timedelta(minutes=30), actor="failsafe")
    snaps = SnapshotService(p.s, db, state, p.ex, p, news=None, ai_configured=False)
    snap = await snaps.refresh()
    d = json.loads(json.dumps(snap.to_dict()))
    assert d["equity"] == gw.equity and d["balance"] == gw.equity and d["currency"] == "USD"
    assert d["account"] == "DEMO" and d["mt5_connected"] is True and d["ai_ok"] is False
    assert d["kill_switch"] is False and "EURUSD" in d["paused_symbols"]
    pos = d["positions"][0]
    assert (pos["ticket"], pos["side"], pos["volume"], pos["sl"], pos["tp"]) == (ticket, "buy", 0.1, 1.0, 1.5)
    assert pos["profit"] == 125.0 and pos["r_multiple"] == 0.25 and pos["source"] == "auto"
    assert pos["risk_pct"] == pytest.approx(d["open_risk_pct"]) and d["open_risk_pct"] > 0
    assert d["max_positions"] == p.s.risk.max_open_positions and d["trades_today"] == 1
    status = snap.to_status()
    assert status["positions"] == 1 and status["approvals"] == 0 and json.dumps(status)
    # The MT5 panel file is written from the same snapshot: old keys unchanged, new ones added.
    bridge = PanelBridge(tmp_path)
    bridge.write_snapshot(snap)
    lines = bridge.status.read_text(encoding="utf-8").splitlines()
    keys = [ln.split("|")[1] for ln in lines if ln.startswith("KV|")]
    assert keys[:11] == ["updated_utc", "mode", "account", "kill_switch", "paused", "equity", "today_pnl",
                         "positions", "approvals", "next_news", "sentiment"]
    assert "open_risk" in keys and "positions_max" in keys
    assert f"POS|{ticket}|EURUSD|BUY|0.1|" in "\n".join(lines)
    assert (await snaps.fresh()) is snap  # recent enough: not rebuilt


# Orchestrator wiring -----------------------------------------------------------------------
async def test_orchestrator_panel_stop_goes_through_control(env, tmp_path, monkeypatch):  # noqa: F811
    import fxbot.core.orchestrator as orch_mod
    from fxbot.config import Secrets
    from fxbot.core.notifier import ConsoleNotifier

    gw = env[0]
    monkeypatch.setattr(orch_mod, "MT5Gateway", lambda secrets: gw)
    monkeypatch.setattr(orch_mod, "with_alias", lambda g, alias: g)
    monkeypatch.setattr(orch_mod, "KILL_FLAG", tmp_path / "kill.flag")
    s, _ = load_settings()
    s = s.model_copy(deep=True)
    s.symbols = ["EURUSD"]
    s.storage.db_path = str(tmp_path / "orch.db")
    legacy = ConsoleNotifier()
    o = orch_mod.Orchestrator(s, Secrets(_env_file=None, openrouter_api_key=None), legacy)
    assert o.settings is s and o.control.bus is o.bus and o.snapshots.get() is None
    await open_positions(o.control, 2)
    o.panel = PanelBridge(tmp_path)
    o.panel.stop_flag.parent.mkdir(parents=True, exist_ok=True)
    o.panel.stop_flag.write_text("STOP ALL from MT5 panel", encoding="utf-8")
    tasks = [asyncio.create_task(orch_mod.run_subscriber(sub, fn)) for sub, fn in o._subs]
    await o.check_kill_switch()
    assert gw.positions == [] and o.state.kill_switch_on and o.control.kill_handled
    await o.check_kill_switch()  # kill switch already handled: no second Stop All
    assert len(close_orders(gw)) == 2
    # A second panel press right after (another channel already did it): no order, but it is reported, not dropped.
    o.panel.stop_flag.write_text("STOP ALL from MT5 panel", encoding="utf-8")
    await o.check_kill_switch()
    assert len(close_orders(gw)) == 2 and not o.panel.stop_flag.exists()
    await o.refresh_snapshot()
    await o.write_panel()
    assert "KV|kill_switch|ON" in o.panel.status.read_text(encoding="utf-8")
    await o._stop_subscribers(tasks)
    assert any(m.startswith("STOP ALL (MT5 panel: STOP ALL from MT5 panel)") for _, m in legacy.messages)
    assert any(m.startswith("MT5 panel STOP ALL: Stop All already done by mt5_panel") for _, m in legacy.messages)
    with o.db.session() as sess:
        assert sess.query(AuditLog).filter_by(actor="mt5_panel", action="stop_all").count() == 2
    await o.news.aclose()


def test_raises_risk_covers_every_settable_key():
    from fxbot.control.settings import RISK_NEUTRAL, RISK_UP_WHEN_HIGHER, RISK_UP_WHEN_LOWER, SETTABLE, raises_risk
    numeric = {k for k, t in SETTABLE.items() if t is not str}
    assert numeric == RISK_UP_WHEN_HIGHER | RISK_UP_WHEN_LOWER | RISK_NEUTRAL
    assert not (RISK_UP_WHEN_HIGHER & RISK_UP_WHEN_LOWER)
    assert raises_risk("ai.on_outage", "skip", "approval") is True
    assert raises_risk("ai.on_outage", "approval", "skip") is False
    assert raises_risk("risk.max_daily_loss_pct", 3.0, 3.0) is False
    assert raises_risk("unknown.key", 1, 2) is True
