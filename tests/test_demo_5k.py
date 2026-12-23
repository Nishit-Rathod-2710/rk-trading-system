"""18 Nov 2026 changes: 5,000 USD demo account, 0.5 lot cap with 5% to 10% risk, book half + trailing stop,
Jev as a human-style trader (entry checklist, trade memory, minding open trades, add-ons), Forex Factory events.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from conftest import real_load_settings
from sqlalchemy import text
from test_backtest_gold import _market, _run, _settings, stub_rules  # noqa: F401
from test_jev import recorded
from test_live import NOW, FakeJev, env, make_pipeline, settings  # noqa: F401

from fxbot.ai.jev_gate import apply_policy, risk_factor
from fxbot.ai.jev_manage import ManageAnswer, guard
from fxbot.ai.jev_manage import apply_policy as manage_policy
from fxbot.ai.memory import load_rows, summarize, trade_memory
from fxbot.config import ConfidenceCfg, MemoryCfg, TradeMgmtCfg
from fxbot.mt5.market_data import MarketData, SymbolSpec
from fxbot.news.calendar import BlackoutCalendar, NewsEvent, parse_forexfactory
from fxbot.risk.sizing import lot_ceiling, size_from_loss_per_lot
from fxbot.storage.db import Database
from fxbot.storage.models import StateKV, Trade
from fxbot.trading.live_manager import LiveManager
from fxbot.trading.management import Bar, Position, apply_decision_sl, on_bar_close, partial_volume

GOLD = SymbolSpec("XAUUSD", 2, 0.01, 0.01, 1.0, 0.01, 100.0, 0.01, 0, 3, 100.0, "XAU", "USD", True)


# Sizing on 5,000 USD -------------------------------------------------------------------------------------------
def test_real_config_trades_one_hundredth_lot_on_a_5k_account():
    """24 Dec 2026, Nishit: every trade is 0.01 lot, whatever the stop, Jev's size factor or the equity."""
    s, _ = real_load_settings()
    r = s.risk
    assert r.max_lots == 0.01 and r.risk_per_trade_pct == 2.0
    cap = lot_ceiling(5000, r.max_lots_per_1000_equity, r.max_lots)
    assert cap == 0.01
    strong = s.ai.max_risk_pct / r.risk_per_trade_pct
    # Stops 1.50, 12.55 and 30 USD away (loss per lot 150, 1,255 and 3,000 USD), Jev half / full / strong.
    for loss_per_lot in (150.0, 1255.0, 3000.0):
        for factor in (0.5, 1.0, strong):
            res = size_from_loss_per_lot(5000, r.risk_per_trade_pct, loss_per_lot, GOLD, factor=factor, max_lots=cap,
                                         min_lot_multiple=r.min_lot_budget_multiple)
            assert res.lots == 0.01, (loss_per_lot, factor, res)
    # The cap is not a floor: a stop that risks more than twice the budget at 0.01 lot is still refused.
    assert size_from_loss_per_lot(5000, r.risk_per_trade_pct, 25_000.0, GOLD, max_lots=cap,
                                  min_lot_multiple=r.min_lot_budget_multiple).lots == 0
    assert lot_ceiling(3000, r.max_lots_per_1000_equity, r.max_lots) == 0.01


def test_lot_cap_still_scales_with_equity_when_set_higher():
    assert lot_ceiling(5000, 0.1, 0.5) == 0.5
    assert lot_ceiling(3000, 0.1, 0.5) == pytest.approx(0.3)
    tight = size_from_loss_per_lot(5000, 2.0, 150.0, GOLD, max_lots=0.5)  # 0.66 lot at 2%: the cap wins
    assert tight.lots == 0.5 and "lot cap" in tight.reason


# Jev entry checklist and risk 5% to 10% ----------------------------------------------------------------------------
def _with_chasing(res, p):
    from fxbot.ai.jev import JevAnswer

    res.answers["chasing"] = JevAnswer(type="noul", noul=p)
    return res


def test_strong_setup_scales_risk_from_5_to_10_pct():
    cfg = ConfidenceCfg()
    top = apply_policy(recorded(decision__choice="take_strong", confidence__score=4.0), cfg)  # confidence 10
    assert top.action == "full" and top.strength == 1.0
    assert risk_factor(top, 5.0, 10.0) == 2.0  # 10%
    mid = apply_policy(recorded(decision__choice="take_strong", confidence__score=3.4), cfg)  # 8.5
    assert risk_factor(mid, 5.0, 10.0) == pytest.approx(1.5)  # 7.5%
    plain = apply_policy(recorded(decision__choice="take", confidence__score=4.0), cfg)
    assert plain.strength == 0 and risk_factor(plain, 5.0, 10.0) == 1.0  # "take" stays at 5%
    no_raise = apply_policy(recorded(decision__choice="take_strong", confidence__score=4.0), cfg)
    assert risk_factor(no_raise, 5.0, None) == 1.0  # ai.max_risk_pct off
    medium_news = apply_policy(recorded(decision__choice="take_strong", confidence__score=4.0,
                                        news_risk__choice="medium"), cfg)
    assert medium_news.action == "half" and risk_factor(medium_news, 5.0, 10.0) == 0.5
    chasing = apply_policy(_with_chasing(recorded(decision__choice="take_strong", confidence__score=4.0), 0.8), cfg)
    assert chasing.action == "half" and "chasing" in chasing.reason


# Book half + trailing stop ------------------------------------------------------------------------------------------
def test_partial_volume_rounding():
    assert partial_volume(0.5, 0.5, 0.01, 0.01) == 0.25
    assert partial_volume(0.05, 0.5, 0.01, 0.01) == 0.02  # 0.03 stays open
    assert partial_volume(0.01, 0.5, 0.01, 0.01) == 0.0  # too small to split


def test_book_half_at_1_5r_then_trail():
    cfg = TradeMgmtCfg.model_validate({"breakeven_at_r": 1.5, "max_trade_duration_hours": 100,
                                       "exit_on_supertrend_flip": False,
                                       "partial": {"enabled": True, "at_r": 1.5, "fraction": 0.5},
                                       "trailing": {"enabled": True, "atr_mult": 2.5}})
    t0 = datetime(2026, 11, 18, 8, 0)
    pos = Position("XAUUSD", "buy", 2000.0, 1990.0, 2025.0, 0.5, t0, 500.0)

    def bar(close, minutes):
        return Bar(t0 + timedelta(minutes=minutes), close, close + 1, close - 1, close, 0.2, 1, 4.0)

    assert on_bar_close(pos, bar(2014.0, 15), t0, cfg).partial_fraction is None  # 1.4R: nothing yet
    d = on_bar_close(pos, bar(2016.0, 30), t0, cfg, be_buffer=0.5)  # 1.6R
    assert d.partial_fraction == 0.5 and d.new_sl == 2000.5 and d.sl_reason == "breakeven"
    apply_decision_sl(pos, d, t0)
    assert pos.partial_done and pos.breakeven_done
    d2 = on_bar_close(pos, bar(2030.0, 45), t0, cfg)
    assert d2.partial_fraction is None and d2.sl_reason == "trailing" and d2.new_sl == 2020.0  # 2030 - 2.5 x 4
    apply_decision_sl(pos, d2, t0)
    assert on_bar_close(pos, bar(2025.0, 60), t0, cfg).new_sl is None  # never loosens


def test_backtest_books_half_and_rides_the_rest(stub_rules):  # noqa: F811
    df = _market("2025-12-01", "2025-12-27")
    k = 310
    stub_rules(lambda t: "buy" if t == df.index[k] else None)
    path = {k + 2: 2017.0, k + 3: 2035.0, k + 4: 2050.0, k + 5: 2040.0}
    closes = np.full(len(df), 2000.0)
    for i, c in path.items():
        closes[i] = c
    closes[k + 6:] = 2020.0
    opens = np.concatenate([[closes[0]], closes[:-1]])
    df["open"], df["close"] = opens, closes
    df["high"], df["low"] = np.maximum(opens, closes) + 0.5, np.minimum(opens, closes) - 0.5
    s = _settings()
    tm = s.trade_management
    tm.breakeven_at_r = 1.5
    tm.partial.enabled, tm.partial.at_r, tm.partial.fraction = True, 1.5, 0.5
    tm.trailing.enabled, tm.trailing.atr_mult = True, 2.5
    r, tf = _run(s, df)
    assert len(tf) == 1 and r.decisions["partial close"] == 1
    t = tf.iloc[0]
    assert t["exit_reason"] == "trailing" and t["exit"] == pytest.approx(2025.0)  # 2050 - 2.5 x ATR 10
    assert 1.85 < t["r"] < 2.15  # half at about +1.6R, half at about +2.4R
    assert r.equity.iloc[-1] == pytest.approx(r.initial_balance + tf["pnl"].sum(), abs=0.05)


# Trade memory (this account only) ------------------------------------------------------------------------------------
def _trade(s, login, r, direction="buy", hour=8, exit_reason="tp", days=0):
    opened = datetime(2026, 11, 10, hour, 0, tzinfo=UTC) + timedelta(days=days)
    s.add(Trade(ticket=int(opened.timestamp()) + login, symbol="XAUUSD", direction=direction, volume=0.1,
                entry_price=4000, sl=3990, tp=4025, initial_risk=100.0, opened_at=opened,
                closed_at=opened + timedelta(hours=3), profit=100.0 * r, r_multiple=r, exit_reason=exit_reason,
                account_login=login))


def test_trade_memory_uses_only_this_account(tmp_path):
    db = Database(tmp_path / "m.db")
    with db.session() as s:
        _trade(s, 111, 2.0, days=0)
        _trade(s, 111, -1.0, days=1, exit_reason="sl")
        _trade(s, 111, 1.5, direction="sell", hour=14, days=2)
        _trade(s, 999, -1.0, days=3)  # another account: must not count
        s.add(Trade(ticket=1, symbol="XAUUSD", direction="buy", volume=0.1, entry_price=1, sl=0.5, tp=2,
                    initial_risk=10, closed_at=datetime(2026, 11, 1, tzinfo=UTC), profit=-10, r_multiple=-1))
    rows = load_rows(db, 111, "XAUUSD")
    assert len(rows) == 3 and rows[0]["direction"] == "sell"  # newest first
    m = summarize(rows, direction="buy", session="London")
    assert m["closed_trades"] == 3 and m["evidence"].startswith("weak")
    assert m["overall"]["win_rate_pct"] == 67 and m["overall"]["total_R"] == 2.5
    assert m["same_setup_as_now"]["trades"] == 2 and m["same_setup_as_now"]["average_R"] == 0.5
    assert m["by_exit_reason"]["sl"] == {"trades": 1, "average_R": -1.0}
    assert m["current_streak"] == "W1" and len(m["last_trades_newest_first"]) == 3
    empty = trade_memory(db, 555, "XAUUSD", MemoryCfg())
    assert empty["closed_trades"] == 0 and empty["evidence"].startswith("none")


# Jev minding open trades ------------------------------------------------------------------------------------------
def test_manage_guard_only_takes_risk_off():
    in_profit = {"open_profit_R": 1.2, "partial_booked": False}
    assert guard(1, "close", 0.8, {}, in_profit, 0.55).action == "close"
    assert guard(1, "close", 0.4, {}, in_profit, 0.55).action == "hold"  # not sure enough
    assert guard(1, "book_half", 0.9, {}, in_profit, 0.55).action == "book_half"
    assert guard(1, "book_half", 0.9, {}, {"open_profit_R": -0.3}, 0.55).action == "hold"
    assert guard(1, "book_half", 0.9, {}, {"open_profit_R": 2, "partial_booked": True}, 0.55).action == "hold"
    assert guard(1, "add_more", 0.9, {}, in_profit, 0.55).action == "hold"  # unknown actions never run
    res = SimpleNamespace(answers={"t7": SimpleNamespace(choice="tighten", probabilities={"tighten": 0.7})})
    assert manage_policy(res, {"7": in_profit, "8": in_profit}, 0.55)[1].note == "no answer"


class FakeManager:
    def __init__(self, action, prob=0.9):
        self.action, self.prob = action, prob
        self.client = SimpleNamespace(model="typesafe/jev-1.14")
        self.states: list[dict] = []

    async def review(self, state, session_id=None):
        self.states.append(state)
        res = SimpleNamespace(served_model="typesafe/jev-1.14", raw={}, latency_ms=1, cost_usd=0.00004)
        return ([guard(int(k), self.action, self.prob, {self.action: self.prob}, row, 0.55)
                 for k, row in state["positions"].items()], res)


def _nudge(gw, pos, r_mult):
    """Last closed bar and the tick at ``r_mult`` R in the trade's favour (EURUSD buy)."""
    risk = abs(pos.price_open - pos.sl)
    px = pos.price_open + r_mult * risk
    df = gw.frames[("EURUSD", "M15")]
    df.iloc[-2, df.columns.get_loc("close")] = px
    df.iloc[-2, df.columns.get_loc("high")] = px + 0.0001
    gw.ticks["EURUSD"] = (px, px + 0.00005)
    return px


async def test_live_book_half_removes_target_and_keeps_ticket(env):  # noqa: F811
    gw, db, state = env
    p, notifier = make_pipeline(env, "auto", FakeJev())
    assert (await p.on_bar_close("EURUSD", NOW)).status == "opened"
    pos = gw.positions[0]
    lots, ticket = pos.volume, pos.ticket
    _nudge(gw, pos, 1.6)
    s = settings()
    tm = s.trade_management
    tm.exit_on_supertrend_flip, tm.breakeven_at_r = False, 1.5
    tm.partial.enabled, tm.trailing.enabled = True, True
    mgr = LiveManager(s, db, MarketData(gw), p.ex, notifier, p.spec)
    actions = await mgr.manage_symbol("EURUSD", NOW + timedelta(minutes=30))
    assert any(a.startswith(f"partial {ticket}") for a in actions), actions
    left = gw.positions[0]
    assert left.ticket == ticket and left.volume == pytest.approx(lots - partial_volume(lots, 0.5, 0.01, 0.01))
    assert left.tp == 0 and left.sl > left.price_open  # no target, stop at breakeven
    assert any("BOOKED" in m for _, m in notifier.messages)
    # The next bar does not book again (volume shows the partial is done); the broker later closes the rest.
    assert not any(a.startswith("partial") for a in await mgr.manage_symbol("EURUSD", NOW + timedelta(minutes=45)))
    gw.broker_close(ticket, left.sl)
    closed = await mgr.sync_closed(NOW + timedelta(hours=1))
    assert len(closed) == 1 and closed[0].profit > 0  # both deals summed: the booked half is in the profit


async def test_live_jev_closes_a_trade_and_never_loosens_a_stop(env):  # noqa: F811
    gw, db, state = env
    p, notifier = make_pipeline(env, "auto", FakeJev())
    await p.on_bar_close("EURUSD", NOW)
    pos = gw.positions[0]
    _nudge(gw, pos, 0.5)  # small profit: no rule fires, so Jev gets the trade
    s = settings()
    s.trade_management.exit_on_supertrend_flip = False
    s.ai.manage.enabled = True
    sl_before = pos.sl
    mgr = LiveManager(s, db, MarketData(gw), p.ex, notifier, p.spec, jev=FakeManager("tighten"), context=p)
    await mgr.manage_symbol("EURUSD", NOW + timedelta(minutes=30))
    assert gw.positions[0].sl >= sl_before
    state_seen = mgr.jev.states[0]
    assert set(state_seen["positions"][str(pos.ticket)]) >= {"open_profit_R", "stop_locks_R", "partial_booked"}
    assert "past_trades" in state_seen
    closer = LiveManager(s, db, MarketData(gw), p.ex, notifier, p.spec, jev=FakeManager("close"), context=p)
    actions = await closer.manage_symbol("EURUSD", NOW + timedelta(minutes=45))
    assert any("jev_close ok=True" in a for a in actions) and gw.positions == []
    with db.session() as s2:
        assert s2.query(Trade).one().exit_reason == "jev_close"
        assert s2.execute(text("select count(*) from ai_verdicts where kind='jev_manage'")).scalar() == 2


# Forex Factory -------------------------------------------------------------------------------------------------
def test_forex_factory_forecast_previous_and_events_view():
    s, _ = real_load_settings()
    now = datetime(2026, 11, 20, 13, 0, tzinfo=UTC)
    items = [
        {"title": "Unemployment Claims", "country": "USD", "date": "2026-11-20T08:30:00-05:00", "impact": "High",
         "forecast": "225K", "previous": "219K"},
        {"title": "PPI m/m", "country": "USD", "date": "2026-11-20T07:30:00-05:00", "impact": "Medium",
         "forecast": "0.2%", "previous": "0.1%"},
        {"title": "German Ifo", "country": "EUR", "date": "2026-11-20T04:00:00-05:00", "impact": "High"},
    ]
    events = parse_forexfactory(items)
    assert events[0].forecast == "225K" and events[0].previous == "219K"
    cal = BlackoutCalendar(events, s.news)
    assert len(cal.events) == 3  # PPI is Medium but on the always-avoid list
    view = cal.events_view("XAUUSD", now)
    assert view["upcoming"][0] == {"event": "Unemployment Claims", "currency": "USD", "impact": "High",
                                   "minutes_until": 30, "forecast": "225K", "previous": "219K"}
    assert view["just_released"][0]["event"] == "PPI m/m" and view["just_released"][0]["minutes_ago"] == 30
    assert all(e["currency"] == "USD" for e in view["upcoming"] + view["just_released"])  # EUR does not move gold


async def test_profitable_trades_go_to_breakeven_before_news_once(env):  # noqa: F811
    gw, db, state = env
    p, notifier = make_pipeline(env, "auto", FakeJev())
    await p.on_bar_close("EURUSD", NOW)
    pos = gw.positions[0]
    _nudge(gw, pos, 0.8)
    s = settings()
    s.news.protect_open_trades.enabled = True
    now = NOW + timedelta(minutes=20)
    cal = BlackoutCalendar([NewsEvent(now + timedelta(minutes=10), "USD", "High", "CPI m/m", "0.3%", "0.2%")],
                           s.news)
    mgr = LiveManager(s, db, MarketData(gw), p.ex, notifier, p.spec)
    done = await mgr.protect_before_news("EURUSD", cal, now)
    assert done and gw.positions[0].sl == pytest.approx(pos.price_open)
    assert any("NEWS AHEAD" in m for _, m in notifier.messages)
    assert await mgr.protect_before_news("EURUSD", cal, now + timedelta(minutes=1)) == []  # once per event
    far = BlackoutCalendar([NewsEvent(now + timedelta(hours=3), "USD", "High", "FOMC", None, None)], s.news)
    assert await mgr.protect_before_news("EURUSD", far, now) == []


# New account and add-ons --------------------------------------------------------------------------------------
async def test_new_account_resets_equity_marks_and_history(env):  # noqa: F811
    gw, db, state = env
    p, _ = make_pipeline(env)
    p._set_kv("initial_equity", {"value": 100_000.0})
    p._set_kv("peak_equity", {"value": 100_641.0})
    p._set_kv("account", {"login": 5058613840})
    assert p.check_account_switch(777, 5000.0, NOW)
    with db.session() as s:
        assert s.get(StateKV, "initial_equity").value == {"value": 5000.0}
        assert s.get(StateKV, "peak_equity").value == {"value": 5000.0}
        assert s.get(StateKV, "account").value["previous_login"] == 5058613840
        for i in range(3):  # three losses on the old account: no cooldown on the new one
            s.add(Trade(ticket=900 + i, symbol="EURUSD", direction="buy", volume=1, entry_price=1, sl=0.9, tp=1.2,
                        initial_risk=100, closed_at=datetime(2026, 1, 5, 10, i, tzinfo=UTC), profit=-100,
                        account_login=5058613840))
    assert not p.check_account_switch(777, 5100.0, NOW)  # same login: nothing reset
    p.ex.login = 777
    acct = await p.account_state(NOW)
    assert acct.consecutive_losses == 0 and acct.trades_today == 0


async def test_add_on_candidate_only_when_open_trades_are_safe(env):  # noqa: F811
    gw, db, state = env
    p, _ = make_pipeline(env, "auto", FakeJev())
    p.s.trade_management.add_ons.enabled = True
    await p.on_bar_close("EURUSD", NOW)
    pos = gw.positions[0]
    idx = pd.date_range("2026-01-06", periods=3, freq="1h", tz="UTC")
    up = pd.DataFrame({"close": [1.2, 1.21, 1.22], "ema_trend": 1.1, "ema_fast": 1.19, "ema_slow": 1.15}, index=idx)
    entry = pd.DataFrame({"atr": [0.001] * 3}, index=idx)
    assert await p.addon_candidate("EURUSD", up, entry) is None  # first trade still at risk
    pos.sl = pos.price_open + 0.0001  # now safe
    sig = await p.addon_candidate("EURUSD", up, entry)
    assert sig is not None and sig.direction == "buy" and sig.context["add_on"]
    assert sig.sl == pytest.approx(sig.entry - 2.0 * 0.001) and sig.reward_risk == pytest.approx(1.5)  # 16 Dec: 1.5R
    down = up.assign(close=[1.0, 1.0, 1.0], ema_fast=1.0, ema_slow=1.05)
    assert await p.addon_candidate("EURUSD", down, entry) is None  # trend turned


def test_answer_type_is_plain():
    a = ManageAnswer(1, "hold", 0.9, {"hold": 0.9})
    assert a.action == "hold" and a.note == ""


# Crossover experiment ---------------------------------------------------------------------------------------------
async def test_crossover_experiment_opens_a_labelled_trade(env, monkeypatch):  # noqa: F811
    import fxbot.core.pipeline as pl
    from fxbot.strategy.signal import CandidateSignal, RuleResult

    gw, db, state = env
    gw.frames[("EURUSD", "H4")] = gw.frames[("EURUSD", "H1")]
    p, notifier = make_pipeline(env, "auto", FakeJev())
    cx = p.s.strategy.crossover
    # the H1 / H4 experiment this test was written for (config/settings.yaml may hold the M15 showcase setting)
    cx.enabled, cx.entry, cx.trend, cx.trend_filter, cx.risk_pct = True, "H1", "H4", True, None
    assert (await p.on_bar_close_crossover("EURUSD", NOW)).reason.startswith("crossover:")  # no cross on this data
    seen = {}

    def fake_eval(symbol, trend, entry, cfg, tf, params):
        seen["params"], seen["tf"] = params, tf
        px = float(entry["close"].iloc[-1])
        atr = float(entry["atr"].iloc[-1])
        sig = CandidateSignal(symbol, tf, "buy", entry.index[-1], px, px - 3 * atr, px + 7.5 * atr, atr, 1.0,
                              ["EMA/SMA 9/21 cross"], {"direction": "buy"},
                              {"leg_id": "EURUSD:s5cross:2026-01-06:up", "opposing_sr": None})
        return RuleResult(sig)

    monkeypatch.setattr(pl, "s5_evaluate", fake_eval)
    out = await p.on_bar_close_crossover("EURUSD", NOW)
    assert out.status == "opened", out.reason
    assert seen["tf"] == "H1" and seen["params"].pair == "9/21" and seen["params"].trend == "trend"
    with db.session() as s:
        t = s.query(Trade).one()
        assert t.strategy == "crossover"
    assert gw.sent[-1]["comment"] == "fxbot crossover"
    assert any("Crossover (" in m for _, m in notifier.messages)
    # the same setup is decided once
    assert "already decided" in (await p.on_bar_close_crossover("EURUSD", NOW)).reason


async def test_crossover_trades_get_their_own_time_limit(env):  # noqa: F811
    gw, db, state = env
    p, notifier = make_pipeline(env, "auto", FakeJev())
    await p.on_bar_close("EURUSD", NOW)
    tickets = [pos.ticket for pos in gw.positions]
    with db.session() as s:
        t = s.query(Trade).one()
        t.opened_at = NOW - timedelta(hours=13)
        t.strategy = "crossover"
    s_ = settings()
    s_.trade_management.max_trade_duration_hours = 12
    s_.trade_management.exit_on_supertrend_flip = False
    s_.strategy.crossover.max_hours = 48
    mgr = LiveManager(s_, db, MarketData(gw), p.ex, notifier, p.spec)
    actions = await mgr.manage_symbol("EURUSD", NOW)
    assert not any("time" in a for a in actions) and [x.ticket for x in gw.positions] == tickets  # 13 h < 48 h
    with db.session() as s:
        s.query(Trade).one().strategy = "london"
    actions = await mgr.manage_symbol("EURUSD", NOW)
    assert any(a.endswith("time ok=True") for a in actions)  # a London trade at 13 h hits its 12 h limit


def test_gold_bot_shows_only_gold_news_and_sentiment(tmp_path):
    from fxbot.control.reads import news_overview
    from fxbot.news.sentiment import SYSTEM, SentimentSnapshot
    from fxbot.news.service import NewsService

    s, _ = real_load_settings()
    now = datetime(2026, 11, 19, 10, 0, tzinfo=UTC)
    svc = NewsService(s, Database(tmp_path / "g.db"), None, tmp_path / "h")
    svc.calendar = BlackoutCalendar([NewsEvent(now + timedelta(hours=2), "EUR", "High", "Final CPI y/y"),
                                     NewsEvent(now + timedelta(hours=3), "AUD", "High", "Employment Change"),
                                     NewsEvent(now + timedelta(hours=4), "USD", "High", "Unemployment Claims")],
                                    s.news)
    svc.sentiment = SentimentSnapshot(now, {"XAU": (-0.75, 0.85), "USD": (0.8, 0.9), "JPY": (-0.3, 0.55),
                                            "GBP": (-0.55, 0.75)}, {}, 41, "m")
    view = news_overview(svc, now_utc=now)
    assert [ev["currency"] for ev in view["events"]] == ["USD"]
    assert set(view["sentiment"]["scores"]) == {"XAU", "USD"}
    assert svc.relevant_currencies() == {"XAU", "USD"}
    assert "Score only XAU (gold) and USD" in SYSTEM and "JPY" not in SYSTEM


def test_only_real_fomc_events_block_gold():
    s, _ = real_load_settings()
    t = datetime(2026, 11, 19, 13, 0, tzinfo=UTC)
    titles = [("Low", "FOMC Member Daly Speaks"), ("Medium", "FOMC Member Waller Speaks"),
              ("Low", "FOMC Financial Stability Report"), ("Low", "FOMC Statement"),
              ("Medium", "Federal Funds Rate"), ("High", "FOMC Meeting Minutes"), ("Low", "FOMC Press Conference"),
              ("High", "Fed Chairman Warsh Speaks")]
    cal = BlackoutCalendar([NewsEvent(t, "USD", i, n) for i, n in titles], s.news)
    assert sorted(e.title for e in cal.events) == ["FOMC Meeting Minutes", "FOMC Press Conference", "FOMC Statement",
                                                   "Fed Chairman Warsh Speaks", "Federal Funds Rate"]
