from __future__ import annotations

from datetime import UTC, datetime, timedelta

import MetaTrader5 as mt5
import pandas as pd
import pytest
from conftest import pin_test_strategy
from fake_mt5 import FakeGateway, symbol_ns
from test_jev import RECORDED
from test_rules import setup_frames

from fxbot.ai.jev import JevError, _parse
from fxbot.ai.jev_gate import apply_policy
from fxbot.config import load_settings
from fxbot.core.notifier import ConsoleNotifier
from fxbot.core.pipeline import Pipeline
from fxbot.core.state import RunState
from fxbot.mt5.market_data import MarketData, SymbolSpec
from fxbot.storage.db import Database
from fxbot.storage.models import Signal, Trade
from fxbot.trading.executor import MAGIC, Executor, filling_mode, size_from_loss_per_lot
from fxbot.trading.live_manager import LiveManager

NOW = datetime(2026, 1, 6, 10, 0, tzinfo=UTC)  # Tuesday, inside all session windows


def settings(mode="auto"):
    s, _ = load_settings()
    s = s.model_copy(deep=True)
    s.mode = mode
    s.symbols = ["EURUSD"]
    s.strategy.min_sl_price = None  # a gold floor in USD; these tests trade EURUSD
    return pin_test_strategy(s)


@pytest.fixture
def env(tmp_path):
    gw = FakeGateway(symbols={"EURUSD": symbol_ns(), "XAUUSD": symbol_ns("XAUUSD", 2, 0.01, 100, "XAU", "USD",
                                                                          tick_value=0.1)})
    trend, entry = setup_frames(1)
    extra = entry.iloc[[-1]].copy()
    extra.index = extra.index + pd.Timedelta(minutes=15)
    gw.frames[("EURUSD", "M15")] = pd.concat([entry, extra])
    gw.frames[("EURUSD", "H1")] = pd.concat([trend, trend.iloc[[-1]].set_axis(
        trend.index[[-1]] + pd.Timedelta(minutes=15))])
    close = float(entry["close"].iloc[-1])
    gw.ticks["EURUSD"] = (close, close + 0.00005)
    db = Database(tmp_path / "t.db")
    state = RunState(db, tmp_path / "kill.flag")
    return gw, db, state


class FakeJev:
    def __init__(self, fail=False, **overrides):
        self.fail = fail
        self.overrides = overrides
        self.client = type("C", (), {"model": "typesafe/jev-1.14"})()
        self.calls = 0

    async def evaluate(self, snap, session_id=None):
        self.calls += 1
        if self.fail:
            raise JevError("HTTP 503")
        import copy

        data = copy.deepcopy(RECORDED)
        for path, value in self.overrides.items():
            q, f = path.split("__")
            data["answers"][q][f] = value
        from fxbot.config import ConfidenceCfg

        return apply_policy(_parse(data, 0.0), ConfidenceCfg())


def make_pipeline(env, mode="auto", jev=None):
    gw, db, state = env
    s = settings(mode)
    ex = Executor(s, gw, state, db)
    notifier = ConsoleNotifier()
    return Pipeline(s, db, state, MarketData(gw), ex, notifier, news=None, jev=jev), notifier


# Executor -----------------------------------------------------------------------
def test_size_from_broker_loss_handles_gold():
    gold = SymbolSpec.from_info(symbol_ns("XAUUSD", 2, 0.01, 100, "XAU", "USD", tick_value=0.1))
    # $10 stop on gold = $1,000 loss per lot (100 oz). 1% of 100k = $1,000 -> 1.00 lot.
    r = size_from_loss_per_lot(100_000, 1.0, 1000.0, gold)
    assert r.lots == 1.0 and r.risk_amount == 1000.0
    # Using the broken tick_value (0.1) would have given 10 lots: never use it for sizing.


async def test_executor_sizes_with_order_calc_profit(env):
    gw, db, state = env
    ex = Executor(settings(), gw, state, db)
    gold = SymbolSpec.from_info(gw.symbols["XAUUSD"])
    r = await ex.size("XAUUSD", "buy", 4000.0, 3990.0, gold, 100_000, 1.0)
    assert r.lots == 1.0


async def test_executor_refuses_live_account_and_kill_switch_and_missing_sl(env):
    gw, db, state = env
    ex = Executor(settings(), gw, state, db)
    spec = SymbolSpec.from_info(gw.symbols["EURUSD"])
    gw.demo = False
    from fxbot.trading.executor import ExecutionError

    with pytest.raises(ExecutionError, match="LIVE"):
        await ex.open_market("EURUSD", "buy", 0.1, 1.0, 1.2, spec, "t")
    gw.demo = True
    assert (await ex.open_market("EURUSD", "buy", 0.1, 0, 1.2, spec, "t")).message.startswith("refusing")
    state.engage_kill_switch("test", actor="pytest")
    assert (await ex.open_market("EURUSD", "buy", 0.1, 1.0, 1.2, spec, "t")).message == "kill switch engaged"
    assert gw.sent == []


async def test_executor_retries_requote_then_succeeds(env):
    gw, db, state = env
    ex = Executor(settings(), gw, state, db)
    spec = SymbolSpec.from_info(gw.symbols["EURUSD"])
    gw.send_script = [mt5.TRADE_RETCODE_REQUOTE]
    res = await ex.open_market("EURUSD", "buy", 0.1, 1.0, 1.5, spec, "t")
    assert res.ok and res.attempts == 2 and len(gw.positions) == 1
    req = gw.sent[-1]
    assert req["magic"] == MAGIC and req["type_filling"] == mt5.ORDER_FILLING_FOK and req["sl"] == 1.0


async def test_executor_reports_algo_trading_off(env):
    gw, db, state = env
    ex = Executor(settings(), gw, state, db)
    gw.send_script = [mt5.TRADE_RETCODE_CLIENT_DISABLES_AT]
    res = await ex.open_market("EURUSD", "buy", 0.1, 1.0, 1.5, SymbolSpec.from_info(gw.symbols["EURUSD"]), "t")
    assert not res.ok and "Algo Trading" in res.message


def test_filling_mode_bits():
    assert filling_mode(SymbolSpec.from_info(symbol_ns())) == mt5.ORDER_FILLING_FOK


# Pipeline -------------------------------------------------------------------------
async def test_pipeline_auto_opens_trade_with_sl_tp(env):
    p, notifier = make_pipeline(env, "auto", FakeJev())
    out = await p.on_bar_close("EURUSD", NOW)
    assert out.status == "opened", out.reason
    gw, db, _ = env
    assert len(gw.positions) == 1 and gw.positions[0].sl and gw.positions[0].tp
    with db.session() as s:
        t = s.query(Trade).one()
        assert t.initial_risk <= 1000 * 1.01 and t.source == "auto"
        assert s.query(Signal).one().outcome == "traded"
    assert any("OPENED" in m for _, m in notifier.messages)
    # Same setup on the next bar is not traded again.
    assert (await p.on_bar_close("EURUSD", NOW + timedelta(minutes=15))).reason in (
        "same setup already decided", "already have an open EURUSD position")


async def test_pipeline_paper_mode_sends_no_order(env):
    p, _ = make_pipeline(env, "paper", FakeJev())
    out = await p.on_bar_close("EURUSD", NOW)
    assert out.status == "paper" and env[0].sent == []


async def test_test_signal_goes_through_auto_pipeline_on_demo(env):
    p, notifier = make_pipeline(env, "auto", FakeJev())
    out = await p.test_signal("EURUSD", "sell", NOW)
    assert out.status == "opened", out.reason
    gw, db, _ = env
    assert len(gw.positions) == 1 and gw.positions[0].sl > gw.positions[0].price_open > gw.positions[0].tp
    with db.session() as s:
        sig = s.query(Signal).one()
        assert sig.outcome == "traded" and "TEST signal" in sig.reasons[0]
    assert any("OPENED" in m and "TEST signal" in m for _, m in notifier.messages)


async def test_test_signal_noai_bypasses_only_jev(env):
    jev = FakeJev(decision__choice="skip")
    p, notifier = make_pipeline(env, "auto", jev)
    out = await p.test_signal("EURUSD", "buy", NOW)
    assert out.status == "skipped" and "Jev: skip" in out.reason and "confidence" in out.reason  # explains why
    assert jev.calls == 1
    out = await p.test_signal("EURUSD", "buy", NOW, skip_ai=True)
    assert out.status == "opened", out.reason
    assert jev.calls == 1  # not asked the second time
    assert any("Jev bypassed" in m for _, m in notifier.messages)


async def test_test_signal_refused_on_live_account(env):
    p, _ = make_pipeline(env, "auto", FakeJev())
    env[0].demo = False
    out = await p.test_signal("EURUSD", "buy", NOW)
    assert out.status == "skipped" and "DEMO" in out.reason and env[0].sent == []


async def test_pipeline_semi_auto_approval_flow(env):
    p, notifier = make_pipeline(env, "semi_auto", FakeJev())
    out = await p.on_bar_close("EURUSD", NOW)
    assert out.status == "approval" and len(notifier.cards) == 1
    card = notifier.cards[0]
    assert card.lots_full > 0 and "Jev" in card.gate_summary
    late = await p.resolve_approval(card.id, approve=True, now=NOW + timedelta(minutes=6))
    assert late.reason == "approval expired" and env[0].sent == []
    await p.on_bar_close("EURUSD", NOW)  # same leg was decided (expired), so no new card
    assert len(notifier.cards) == 1


async def test_pipeline_semi_auto_approve_in_time(env):
    p, notifier = make_pipeline(env, "semi_auto", FakeJev())
    await p.on_bar_close("EURUSD", NOW)
    res = await p.resolve_approval(notifier.cards[0].id, approve=True, now=NOW + timedelta(minutes=1))
    assert res.status == "opened" and len(env[0].positions) == 1
    with env[1].session() as s:
        assert s.query(Trade).one().source == "approved"


async def test_pipeline_rejection_and_expiry(env):
    p, notifier = make_pipeline(env, "semi_auto", FakeJev())
    await p.on_bar_close("EURUSD", NOW)
    card = notifier.cards[0]
    assert (await p.resolve_approval(card.id, approve=False)).reason == "rejected"
    assert await p.resolve_approval(card.id, approve=True) is None  # already resolved
    assert env[0].sent == []


async def test_pipeline_ai_outage_asks_for_approval_even_in_auto(env):
    p, notifier = make_pipeline(env, "auto", FakeJev(fail=True))
    out = await p.on_bar_close("EURUSD", NOW)
    assert out.status == "approval" and "AI unavailable" in notifier.cards[0].gate_summary
    assert env[0].sent == []


async def test_pipeline_jev_skip_and_half(env):
    p, _ = make_pipeline(env, "auto", FakeJev(decision__choice="skip"))
    assert (await p.on_bar_close("EURUSD", NOW)).status == "skipped"


async def test_pipeline_half_size(env, tmp_path):
    p, _ = make_pipeline(env, "auto", FakeJev(decision__choice="take_half"))
    out = await p.on_bar_close("EURUSD", NOW)
    assert out.status == "opened"
    with env[1].session() as s:
        assert s.query(Trade).one().initial_risk <= 500 * 1.01


async def test_pipeline_blocked_by_kill_switch_and_session(env):
    gw, db, state = env
    p, _ = make_pipeline(env, "auto", FakeJev())
    state.engage_kill_switch("x", actor="pytest")
    assert (await p.on_bar_close("EURUSD", NOW)).reason == "kill switch engaged"
    state.reset_kill_switch(actor="pytest")
    saturday = datetime(2026, 1, 10, 10, 0, tzinfo=UTC)
    assert (await p.on_bar_close("EURUSD", saturday)).reason == "weekend"


# Live manager -------------------------------------------------------------------
async def test_live_manager_breakeven_and_close_sync(env):
    gw, db, state = env
    p, notifier = make_pipeline(env, "auto", FakeJev())
    assert (await p.on_bar_close("EURUSD", NOW)).status == "opened"
    pos = gw.positions[0]
    risk = abs(pos.price_open - pos.sl)
    # Price moves 1.2R in our favour on the last closed bar -> breakeven.
    df = gw.frames[("EURUSD", "M15")]
    up = pos.price_open + 1.2 * risk
    df.iloc[-2, df.columns.get_loc("close")] = up
    df.iloc[-2, df.columns.get_loc("high")] = up + 0.0001
    gw.ticks["EURUSD"] = (up, up + 0.00005)
    s = settings()
    s.trade_management.exit_on_supertrend_flip = False
    mgr = LiveManager(s, db, MarketData(gw), p.ex, notifier, p.spec)
    actions = await mgr.manage_symbol("EURUSD", NOW + timedelta(minutes=30))
    assert any("breakeven" in a for a in actions), actions
    assert gw.positions[0].sl > pos.price_open
    # Broker then stops the trade out at the breakeven SL.
    gw.broker_close(pos.ticket, gw.positions[0].sl)
    closed = await mgr.sync_closed(NOW + timedelta(hours=1))
    assert len(closed) == 1
    with db.session() as s2:
        t = s2.query(Trade).one()
        assert t.closed_at is not None and t.exit_reason == "sl" and t.profit is not None
        assert abs(t.profit) < 1_000  # the 100k balance deposit must not count as trade profit
    assert any("CLOSED" in m for _, m in notifier.messages)


async def test_executor_reports_algo_button_off_before_checking(env):
    gw, db, state = env
    ex = Executor(settings(), gw, state, db)
    gw.algo_enabled = False
    res = await ex.open_market("EURUSD", "buy", 0.1, 1.0, 1.5, SymbolSpec.from_info(gw.symbols["EURUSD"]), "t")
    assert not res.ok and "Algo Trading is switched off" in res.message and gw.checks == []


async def test_executor_shows_mt5_last_error_when_check_returns_nothing(env):
    gw, db, state = env
    ex = Executor(settings(), gw, state, db)
    gw.check_returns_none = True
    res = await ex.open_market("EURUSD", "buy", 0.1, 1.0, 1.5, SymbolSpec.from_info(gw.symbols["EURUSD"]), "t")
    assert not res.ok and "last_error (-2, 'Invalid arguments')" in res.message and gw.sent == []
