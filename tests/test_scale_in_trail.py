"""29 Dec 2026 changes: adding to a winning trade (up to 4 bot trades, 0.10 lot together, inside the day loss
limit), the live trailing stop from +10 USD, and booking part of the profit when price goes flat."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import MetaTrader5 as mt5
import numpy as np
import pandas as pd
import pytest
from conftest import real_load_settings
from fake_mt5 import FakeGateway, gold_ns

from fxbot.config import ConsolidationCfg, LimitViolation, LiveTrailCfg, RiskCfg, TradeMgmtCfg, check_hard_limits
from fxbot.control.settings import prepare_setting
from fxbot.core.notifier import NOT_FOR_TELEGRAM, ConsoleNotifier
from fxbot.core.pipeline import Pipeline
from fxbot.core.state import RunState
from fxbot.mt5.market_data import MarketData, SymbolSpec
from fxbot.risk.limits import AccountState, OpenPosition, bot_lots_left, check_new_trade, daily_loss_room_pct
from fxbot.risk.sizing import size_from_loss_per_lot
from fxbot.storage.db import Database
from fxbot.storage.models import Trade
from fxbot.trading.executor import MAGIC, Executor
from fxbot.trading.live_manager import LiveManager
from fxbot.trading.management import (
    Bar,
    Holding,
    Position,
    consolidation_due,
    consolidation_flags,
    on_bar_close,
    on_live_price,
    plan_consolidation,
    trail_gap,
)

NOW = datetime(2026, 1, 6, 10, 0, tzinfo=UTC)  # Tuesday, server 12:00
SPEC = SymbolSpec.from_info(gold_ns())
TRAIL = LiveTrailCfg(enabled=True)


# Config ------------------------------------------------------------------------------------------------------------
def test_real_config_and_hard_limit():
    s, h = real_load_settings()
    r, tm = s.risk, s.trade_management
    assert (r.max_bot_positions, r.max_total_bot_lots, r.scale_in_only_in_profit) == (4, 0.10, True)
    assert (r.max_lots, r.manual_max_lots) == (0.01, 0.5)  # unchanged: 0.01 lot a bot trade, 0.5 by hand
    lt = tm.live_trail
    assert (lt.start_profit, lt.gap_start, lt.gap_end, lt.gap_end_profit, lt.target_r) == (20, 15, 10, 40, 2.5)
    assert tm.consolidation.enabled and lt.enabled and not tm.trailing.enabled
    with pytest.raises(ValueError, match="max_total_bot_lots"):
        prepare_setting(s, h, "risk.max_total_bot_lots", "0.11")
    with pytest.raises(ValueError, match="gap_start"):
        prepare_setting(s, h, "trade_management.live_trail.gap_start", "21")
    s.risk.max_total_bot_lots = None
    with pytest.raises(LimitViolation):
        check_hard_limits(s, h)


# Point 1: scale-in limits --------------------------------------------------------------------------------------------
def pos_(profit=True, volume=0.01, manual=False, **kw):
    return OpenPosition("XAUUSD", "buy", "XAU", "USD", entry=3600.0, volume=volume, manual=manual, in_profit=profit,
                        **kw)


def acct(opens, equity=5000.0, day_start=5000.0):
    return AccountState(equity, day_start, 5000.0, 5000.0, 0, opens)


def new(opens, manual=False, **kw):
    cfg = RiskCfg(max_open_positions=6, max_positions_per_symbol=6, max_bot_positions=4, max_total_bot_lots=0.10,
                  scale_in_only_in_profit=True, **kw)
    return check_new_trade(acct(opens), "XAUUSD", "XAU", "USD", cfg, NOW.replace(tzinfo=None), manual=manual)


def test_scale_in_needs_profit_and_stops_at_four_trades():
    assert new([]).ok and new([pos_()]).ok and new([pos_()] * 3).ok
    assert "limit 4" in new([pos_()] * 4).reason
    assert "not in profit" in new([pos_(), pos_(profit=False)]).reason
    assert "not in profit" in new([pos_(profit=None)]).reason  # unknown counts as not in profit


def test_lot_total_counts_bot_trades_only():
    cfg = RiskCfg(max_total_bot_lots=0.10)
    assert bot_lots_left(acct([pos_(volume=0.04), pos_(volume=0.03), pos_(volume=0.5, manual=True)]), cfg) == 0.03
    assert "0.1 lot total" in new([pos_(volume=0.06), pos_(volume=0.04)]).reason
    assert new([pos_(volume=0.5, manual=True, profit=False)]).ok  # a losing manual trade does not hold the bot back
    assert new([pos_(profit=False)] * 4, manual=True).ok  # and the bot rules do not hold a manual trade back


def test_day_loss_room_sees_a_loss_hidden_by_open_profit():
    cfg = RiskCfg(max_daily_loss_pct=5.0)
    # 200 USD lost today, hidden by 200 USD open profit; the open trade's stop is at breakeven (risk 0).
    a = acct([pos_(risk_pct=0.0, drop_pct=4.0)])
    assert daily_loss_room_pct(a, cfg) == pytest.approx(1.0)  # was 5.0: a new full-risk trade could have lost 9%
    assert daily_loss_room_pct(acct([pos_(risk_pct=1.0)]), cfg) == pytest.approx(4.0)  # drop unknown: as before


def test_min_lot_never_breaks_the_day_loss_room():
    # Budget 1% = 50 USD; 0.01 lot risks 80 USD (inside 2x the budget) but only 1.2% = 60 USD of the day is left.
    kw = dict(equity=5000, risk_pct=1.0, loss_per_lot=8000, spec=SPEC, min_lot_multiple=2.0)
    assert size_from_loss_per_lot(**kw, max_risk_pct=5.0).lots == 0.01
    assert size_from_loss_per_lot(**kw, max_risk_pct=1.2).lots == 0.0


# Point 2: live trailing stop -----------------------------------------------------------------------------------------
def gold_pos(direction="buy", entry=3600.0, r=20.0, volume=0.01):
    sg = 1 if direction == "buy" else -1
    return Position("XAUUSD", direction, entry, entry - sg * r, entry + sg * 1.5 * r, volume, NOW, 20.0)


def test_gap_narrows_from_8_to_5():
    assert [trail_gap(g, TRAIL) for g in (10, 15, 20, 40)] == [8, 6.5, 5, 5]


def test_live_tuning_locks_5_usd_at_plus_20():
    cfg = real_load_settings()[0].trade_management.live_trail
    p = gold_pos()
    assert on_live_price(p, 3619.9, cfg).new_sl is None
    assert [on_live_price(p, 3600.0 + g, cfg).new_sl for g in (20, 30, 40, 50)] == [3605, 3617.5, 3630, 3640]


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_trailing_starts_at_10_usd_and_never_moves_back(direction):
    p = gold_pos(direction)
    at = lambda gain: p.entry + p.sign * gain  # noqa: E731
    d = on_live_price(p, at(9.9), TRAIL)
    assert d.new_sl is None and d.new_tp is None
    d = on_live_price(p, at(10), TRAIL)
    assert d.new_sl == pytest.approx(at(2)) and d.new_tp == pytest.approx(at(50))  # locks 2 USD, target 1.5R -> 2.5R
    p.sl, p.tp = d.new_sl, d.new_tp
    d = on_live_price(p, at(20), TRAIL)
    assert d.new_sl == pytest.approx(at(15)) and d.new_tp is None
    p.sl = d.new_sl
    for gain in (17, 12, 20.3):  # profit falls back, or grows by less than the 0.5 USD step: the stop stays
        assert on_live_price(p, at(gain), TRAIL).new_sl is None


def test_small_trade_is_not_stuck_on_the_half_close_between_1_5r_and_2_5r():
    tm = TradeMgmtCfg.model_validate({"breakeven_at_r": 1.5, "exit_on_supertrend_flip": False,
                                      "partial": {"enabled": True, "at_r": 1.5}, "lock_profit": {"enabled": True}})
    p = gold_pos()
    bar = Bar(NOW, 3632, 3633, 3631, 3632, 0.2, 0, 8.0)
    assert on_bar_close(p, bar, NOW, tm).partial_fraction == 0.5
    p.can_split = False
    d = on_bar_close(p, bar, NOW, tm)
    assert d.partial_fraction is None and d.sl_reason == "lock_profit"


# Point 3: consolidation ----------------------------------------------------------------------------------------------
CONS = ConsolidationCfg(enabled=True)


def frame(closes, half=1.0):
    c = np.asarray(closes, float)
    idx = pd.date_range("2026-01-05 12:00", periods=len(c), freq="15min", tz="UTC")
    return pd.DataFrame({"open": c, "high": c + half, "low": c - half, "close": c, "atr": 8.0, "tick_volume": 100,
                         "spread": 20, "real_volume": 0}, index=idx)


def test_flat_price_is_found_and_booked_once_per_stretch():
    up, flat = list(np.arange(3560, 3620, 5.0)), [3620, 3621, 3619, 3620, 3621, 3620, 3619]
    df = frame(up + flat)
    f = consolidation_flags(df, CONS)
    assert not f.iloc[: len(up)].any() and f.iloc[-1]
    assert consolidation_due(f, CONS, None)
    assert not consolidation_due(f, CONS, df.index[-2])  # same stretch
    again = frame(up + flat + [3630, 3640, 3650] + [3650, 3651, 3650, 3649, 3650, 3651])
    f2 = consolidation_flags(again, CONS)
    assert consolidation_due(f2, CONS, df.index[-1])  # price left the range, then went flat again


def h(key, profit, split=False, **kw):
    return Holding(key, profit, split, **kw)


def test_plan_closes_half_of_the_small_trades_and_protects_a_single_one():
    assert plan_consolidation([h(1, 25), h(2, 15), h(3, 9), h(4, 4)], CONS) == {1: "close", 2: "close"}
    assert plan_consolidation([h(1, 25), h(2, 15), h(3, 9)], CONS) == {1: "close"}
    assert plan_consolidation([h(1, 12)], CONS) == {1: "protect"}
    assert plan_consolidation([h(1, 1.9)], CONS) == {} == plan_consolidation([h(1, -5), h(2, 1)], CONS)
    assert plan_consolidation([h(1, 12, seasoned=False)], CONS) == {}  # opened inside the flat stretch
    assert plan_consolidation([h(1, 12, True), h(2, 9)], CONS) == {1: "split", 2: "protect"}
    assert plan_consolidation([h(1, 12, True, partial_done=True)], CONS) == {}


# Live, on the fake MT5 -----------------------------------------------------------------------------------------------
@pytest.fixture
def live(tmp_path):
    s, _ = real_load_settings()
    s = s.model_copy(deep=True)
    s.ai.manage.enabled = False
    s.trade_management.live_trail = TRAIL.model_copy()  # 8 to 5 USD from +10, whatever the live tuning is
    gw = FakeGateway(symbols={"XAUUSD": gold_ns()}, equity=5000.0)
    gw.frames[("XAUUSD", "M15")] = frame(np.arange(3300, 3600, 5.0))
    gw.ticks["XAUUSD"] = (3600.0, 3600.2)
    db = Database(tmp_path / "t.db")
    ex = Executor(s, gw, RunState(db, tmp_path / "k"), db)
    note = ConsoleNotifier()
    pipe = Pipeline(s, db, ex.state, MarketData(gw), ex, note, news=None, jev=None)
    return gw, db, LiveManager(s, db, MarketData(gw), ex, note, pipe.spec), pipe, note


async def open_(live, price=3600.0, volume=0.01, source="auto", r=20.0, hours_ago=3.0):
    gw, db, mgr, _, _ = live
    req = {"action": mt5.TRADE_ACTION_DEAL, "symbol": "XAUUSD", "type": mt5.ORDER_TYPE_BUY, "price": price,
           "volume": volume, "sl": price - r, "tp": price + 1.5 * r, "magic": MAGIC}
    ticket = gw.order_send(req).order
    with db.session() as s:
        s.add(Trade(ticket=ticket, symbol="XAUUSD", direction="buy", volume=volume, entry_price=price, sl=price - r,
                    tp=price + 1.5 * r, initial_risk=r * volume * 100, source=source, sl_history=[], account_login=1,
                    opened_at=NOW - timedelta(hours=hours_ago), strategy="london"))
    return ticket


def at(gw, ticket):
    return next((p for p in gw.positions if p.ticket == ticket), None)


async def test_live_trail_follows_price_and_moves_the_target(live):
    gw, db, mgr, _, note = live
    t, hand = await open_(live), await open_(live, source="manual")
    gw.ticks["XAUUSD"] = (3609.9, 3610.1)
    assert await mgr.trail_live("XAUUSD", NOW) == []
    gw.ticks["XAUUSD"] = (3610.0, 3610.2)
    await mgr.trail_live("XAUUSD", NOW)
    assert (at(gw, t).sl, at(gw, t).tp) == (3602.0, 3650.0)
    assert (at(gw, hand).sl, at(gw, hand).tp) == (3602.0, 3630.0)  # a target set by hand stays
    gw.ticks["XAUUSD"] = (3620.0, 3620.2)
    await mgr.trail_live("XAUUSD", NOW)
    assert at(gw, t).sl == 3615.0
    gw.ticks["XAUUSD"] = (3616.0, 3616.2)
    assert await mgr.trail_live("XAUUSD", NOW) == [] and at(gw, t).sl == 3615.0
    mine = [data for _, text, data in note.events if data.get("ticket") == t]
    assert [bool(x.get(NOT_FOR_TELEGRAM)) for x in mine] == [False, True]  # Telegram hears the start only


async def test_a_slower_step_cannot_loosen_the_live_stop(live):
    gw, _, mgr, _, _ = live
    t = await open_(live)
    stale = type("P", (), {"ticket": t, "sl": 3580.0, "tp": 3630.0})()  # as Jev's review read it before the move
    gw.ticks["XAUUSD"] = (3620.0, 3620.2)
    await mgr.trail_live("XAUUSD", NOW)
    assert "skipped" in await mgr._move_sl(stale, "XAUUSD", SPEC, 3606.0, "jev_tighten", NOW)
    assert (at(gw, t).sl, at(gw, t).tp) == (3615.0, 3650.0)
    await mgr._move_sl(stale, "XAUUSD", SPEC, 3617.0, "jev_tighten", NOW)
    assert (at(gw, t).sl, at(gw, t).tp) == (3617.0, 3650.0)  # tighter is fine, and the moved target survives


async def test_refused_stop_change_waits_and_is_reported_once(live):
    gw, _, mgr, _, note = live
    t = await open_(live)
    gw.ticks["XAUUSD"] = (3612.0, 3612.2)
    gw.send_script = [mt5.TRADE_RETCODE_REJECT] * 2
    await mgr.trail_live("XAUUSD", NOW)
    assert await mgr.trail_live("XAUUSD", NOW + timedelta(seconds=10)) == []
    await mgr.trail_live("XAUUSD", NOW + timedelta(seconds=31))
    await mgr.trail_live("XAUUSD", NOW + timedelta(seconds=62))
    assert at(gw, t).sl > 3600 and sum(level == "error" for level, _ in note.messages) == 1


def flat_frame():
    df = frame(list(np.arange(3300, 3625, 5.0)) + [3625, 3626, 3624, 3625, 3626, 3625, 3625])
    return df.set_axis(pd.date_range(end="2026-01-06 12:00", periods=len(df), freq="15min", tz="UTC"))


async def test_consolidation_closes_half_of_four_trades_once(live):
    gw, db, mgr, _, _ = live
    tickets = [await open_(live, price=x) for x in (3600.0, 3607.0, 3614.0, 3621.0)]
    gw.ticks["XAUUSD"] = (3625.0, 3625.2)
    df = flat_frame()
    out = await mgr.book_consolidation("XAUUSD", df, SPEC, NOW)
    assert set(out) == set(tickets[:2]) and [p.ticket for p in gw.positions] == tickets[2:]
    assert await mgr.book_consolidation("XAUUSD", df, SPEC, NOW) == {}  # same flat stretch, also after a restart
    with db.session() as s:
        assert {t.exit_reason for t in s.query(Trade).filter(Trade.ticket.in_(tickets[:2]))} == {"consolidation"}


async def test_consolidation_protects_a_single_small_trade_and_splits_a_large_one(live):
    gw, _, mgr, _, _ = live
    t = await open_(live, price=3617.0)
    gw.ticks["XAUUSD"] = (3625.0, 3625.2)
    await mgr.book_consolidation("XAUUSD", flat_frame(), SPEC, NOW)
    assert at(gw, t).volume == 0.01 and 3617.0 < at(gw, t).sl < 3618.0
    big = await open_(live, price=3617.0, volume=0.04, source="manual")
    with mgr.db.session() as s:
        from fxbot.storage.models import StateKV
        s.delete(s.get(StateKV, "consolidation_booked:XAUUSD"))
    await mgr.book_consolidation("XAUUSD", flat_frame(), SPEC, NOW)
    assert at(gw, big).volume == 0.02 and at(gw, big).sl > 3617.0


async def test_account_state_feeds_the_scale_in_rules(live):
    gw, _, _, pipe, _ = live
    await open_(live)
    await open_(live, volume=0.3, source="manual")
    for bid, ok in ((3595.0, False), (3612.0, True)):
        gw.ticks["XAUUSD"] = (bid, bid + 0.2)
        a = await pipe.account_state(NOW)
        assert [p.manual for p in a.open_positions] == [False, True]
        assert all(p.in_profit is ok and p.volume for p in a.open_positions)
        assert bot_lots_left(a, pipe.s.risk) == 0.09
        lim = check_new_trade(a, "XAUUSD", "XAU", "USD", RiskCfg(
            max_daily_loss_pct=50, max_total_open_risk_pct=50, scale_in_only_in_profit=True), NOW.replace(tzinfo=None))
        assert lim.ok is ok, lim.reason
    assert a.open_positions[0].drop_pct == pytest.approx((3612 - 3580) / 5000 * 100)  # open profit plus the risk


async def test_size_is_cut_to_the_lots_left(live):
    _, _, _, pipe, _ = live
    pipe.s.risk.max_lots, pipe.s.risk.risk_per_trade_pct = 0.05, 10.0
    kw = dict(symbol="XAUUSD", direction="buy", entry=3600.0, sl=3590.0, spec=SPEC, equity=5000, factor=1.0)
    assert (await pipe.ex.size(**kw)).lots == 0.05
    assert (await pipe.ex.size(**kw, lots_left=0.02)).lots == 0.02
