"""Phase G1: gold rules (N positions, open-risk cap, spacing, direction, spread vs ATR, margin, daily break,
alias, USD blackout, gold sentiment, Jev gold snapshot, Telegram defaults) and an XAUUSD pipeline end to end."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

import MetaTrader5 as mt5
import numpy as np
import pandas as pd
import pytest
from conftest import make_ohlc, pin_test_strategy, real_load_settings
from fake_mt5 import FakeGateway, gold_ns
from test_live import FakeJev
from test_rules import setup_frames

from fxbot.ai.snapshot import daily_open, gold_context, trading_session
from fxbot.config import NewsCfg, RiskCfg, SentimentCfg, SessionCfg, Settings, check_hard_limits, load_settings
from fxbot.core.notifier import ConsoleNotifier
from fxbot.core.pipeline import Pipeline
from fxbot.core.state import RunState
from fxbot.mt5.alias import AliasGateway, with_alias
from fxbot.mt5.market_data import MarketData, SymbolSpec
from fxbot.news.calendar import BlackoutCalendar, NewsEvent, news_currencies
from fxbot.news.rss import tag_currencies
from fxbot.news.sentiment import sentiment_filter, symbol_score
from fxbot.risk.limits import (
    AccountState,
    OpenPosition,
    check_new_trade,
    in_daily_break,
    open_risk_pct,
    remaining_risk_pct,
    session_block,
)
from fxbot.risk.sizing import size_from_loss_per_lot
from fxbot.risk.verification import MarginCheck, check_free_margin, spread_failure, verify
from fxbot.storage.db import Database
from fxbot.storage.models import Signal, Trade
from fxbot.strategy.signal import CandidateSignal
from fxbot.telegram.logic import parse_manual_args, parse_testsignal_args, prepare_setting
from fxbot.trading.executor import Executor
from fxbot.trading.failsafe import JumpDetector
from fxbot.trading.live_manager import LiveManager

GOLD = SymbolSpec.from_info(gold_ns())
CFG = RiskCfg()  # gold defaults: N 5, open-risk cap 3%, spacing 1 ATR, same direction only
NOW = datetime(2026, 11, 10, 12, 0)


def acct(opens=(), **kw) -> AccountState:
    base = dict(equity=100_000, day_start_equity=100_000, peak_equity=100_000, initial_equity=100_000,
                trades_today=0, open_positions=list(opens))
    base.update(kw)
    return AccountState(**base)


def gpos(entry, direction="buy", risk_pct=1.0, minute=0, ticket=None) -> OpenPosition:
    return OpenPosition("XAUUSD", direction, "XAU", "USD", risk_pct, entry, NOW + timedelta(minutes=minute), ticket)


def new(a, direction="buy", entry=4000.0, atr=8.0, cfg=CFG):
    return check_new_trade(a, "XAUUSD", "XAU", "USD", cfg, NOW, direction=direction, entry=entry, atr=atr)


# Limits -----------------------------------------------------------------------------
def test_n_positions_per_symbol():
    opens = [gpos(3900 + 20 * i, risk_pct=0.5, minute=i) for i in range(5)]
    r = new(acct(opens), entry=4100, cfg=RiskCfg(max_open_positions=6))
    assert not r.ok and "5 open XAUUSD positions, limit 5" in r.reason
    assert not new(acct(opens), entry=4100).ok  # also the account-wide N = 5
    assert new(acct(opens[:4]), entry=4100).ok
    assert not new(acct(opens[:2]), entry=4100, cfg=RiskCfg(max_positions_per_symbol=2)).ok


def test_total_open_risk_cap():
    opens = [gpos(3900, minute=0), gpos(3920, minute=1), gpos(3940, minute=2)]  # 3 x 1% = cap
    assert open_risk_pct(acct(opens)) == pytest.approx(3.0)
    r = new(acct(opens), entry=4000)
    assert not r.ok and "open risk 3.00% is at the 3.0% cap" in r.reason
    # A trade moved to breakeven carries no risk any more, which frees budget.
    opens[0] = gpos(3900, risk_pct=0.0)
    assert new(acct(opens), entry=4000).ok
    assert remaining_risk_pct(acct(opens), CFG) == pytest.approx(1.0)


def test_entry_spacing_from_newest_entry():
    opens = [gpos(3950, minute=0), gpos(4000, minute=5)]  # newest is 4000
    r = new(acct(opens), entry=4004, atr=8)
    assert not r.ok and "0.50 ATR from the last XAUUSD entry 4000" in r.reason
    assert new(acct(opens), entry=4008, atr=8).ok  # exactly 1 ATR
    assert new(acct(opens), entry=3992, atr=8).ok  # spacing works both ways
    assert new(acct(opens), entry=4004, atr=8, cfg=RiskCfg(min_entry_spacing_atr=0)).ok
    # Without direction / entry / ATR (the backtester) spacing and direction are not checked.
    assert check_new_trade(acct(opens), "XAUUSD", "XAU", "USD", CFG, NOW).ok


def test_same_direction_only_switch():
    opens = [gpos(4000, "buy")]
    r = new(acct(opens), "sell", entry=3950)
    assert not r.ok and "same_direction_only" in r.reason
    assert new(acct(opens), "sell", entry=3950, cfg=RiskCfg(same_direction_only=False)).ok


def test_gold_daily_break_crosses_midnight_and_friday_close():
    s = SessionCfg(daily_break_start=time(22, 55), daily_break_end=time(1, 15), friday_cutoff_hour=21)
    tue = datetime(2026, 11, 10)
    assert session_block(tue.replace(hour=22, minute=54), s) is None
    assert session_block(tue.replace(hour=22, minute=55), s).startswith("daily break (22:55 to 01:15")
    assert session_block(tue.replace(hour=23, minute=59), s).startswith("daily break")
    assert session_block(datetime(2026, 11, 11, 0, 30), s).startswith("daily break")
    assert session_block(datetime(2026, 11, 11, 1, 14), s).startswith("daily break")
    assert session_block(datetime(2026, 11, 11, 1, 15), s) is None  # end is exclusive
    assert session_block(datetime(2026, 11, 13, 20, 59), s) is None
    assert session_block(datetime(2026, 11, 13, 21, 0), s).startswith("Friday")
    assert in_daily_break(datetime(2026, 11, 11, 1, 5), s) and not in_daily_break(datetime(2026, 11, 11, 2), s)
    # A break that does not cross midnight works too.
    s2 = SessionCfg(daily_break_start=time(0, 0), daily_break_end=time(1, 0))
    assert session_block(datetime(2026, 11, 11, 0, 30), s2) and session_block(datetime(2026, 11, 11, 1, 0), s2) is None


def test_live_config_uses_gold_session():
    s, _ = load_settings()
    assert s.risk.session.daily_break_start == time(22, 55) and s.risk.session.daily_break_end == time(1, 15)
    assert s.risk.session.rollover_start is None and s.risk.session.friday_cutoff_hour == 21


# Verification -------------------------------------------------------------------------
def gsig(direction="buy", entry=4000.0, sl=3984.0, tp=4032.0, atr=8.0) -> CandidateSignal:
    return CandidateSignal("XAUUSD", "M15", direction, pd.Timestamp("2026-11-10", tz="UTC"), entry, sl, tp, atr, 0.8)


def test_spread_vs_atr_and_price_ceiling():
    cfg = RiskCfg(max_spread_atr=0.10, max_spread_price=0.60)
    assert spread_failure(0.30, 8.0, cfg) is None
    assert "ATR" in spread_failure(0.50, 4.0, cfg)  # 0.125 ATR on a quiet market
    assert "price ceiling" in spread_failure(0.70, 10.0, cfg)  # 0.07 ATR but above 0.60 USD
    assert spread_failure(0.25, 8.0, RiskCfg(max_spread_atr=None, max_spread_price=None, max_spread_points=20),
                          0.01).startswith("spread 25 pts")
    assert verify(gsig(), GOLD, cfg, spread_points=30).passed  # 0.30 USD
    v = verify(gsig(atr=4.0), GOLD, cfg, spread_points=50)
    assert not v.passed and "ATR" in v.failures[0]


def test_min_sl_price():
    assert verify(gsig(), GOLD, CFG, 30, min_sl_price=5.0).passed  # 16 USD stop
    v = verify(gsig(sl=3997.0, tp=4006.0), GOLD, CFG, 30, min_sl_price=5.0)
    assert not v.passed and "below the 5.0 minimum in price" in " ".join(v.failures)
    assert verify(gsig(sl=3997.0, tp=4006.0), GOLD, CFG, 30).passed  # no floor given


def test_margin_refusal():
    ok = check_free_margin(100_000, 100_000, 3_900, 50)
    assert ok.ok and ok.free_after_pct == pytest.approx(96.1)
    bad = check_free_margin(100_000, 55_000, 7_800, 50)
    assert not bad.ok and "below 50%" in bad.reason
    v = verify(gsig(), GOLD, CFG, 30, margin=bad)
    assert not v.passed and v.failures[-1].startswith("margin:")
    assert verify(gsig(), GOLD, CFG, 30, margin=MarginCheck(True, "fine")).passed


# Sizing -------------------------------------------------------------------------------
def test_gold_sizing_with_order_calc_profit_and_open_risk_cap():
    # 16 USD stop = 1,600 USD per lot (100 oz). Full 1% = 1,000 USD -> 0.62 lots.
    full = size_from_loss_per_lot(100_000, 1.0, 1600.0, GOLD)
    assert full.lots == 0.62 and full.reason == "ok"
    # Only 0.5% left under the cap: half size.
    capped = size_from_loss_per_lot(100_000, 1.0, 1600.0, GOLD, max_risk_pct=0.5)
    assert capped.lots == 0.31 and "capped to 0.50%" in capped.reason
    # A Jev half-size trade below the remaining budget is not affected.
    assert size_from_loss_per_lot(100_000, 1.0, 1600.0, GOLD, factor=0.5, max_risk_pct=0.8).lots == 0.31
    # Budget too small for the minimum lot: skip with a clear reason.
    none = size_from_loss_per_lot(100_000, 1.0, 1600.0, GOLD, max_risk_pct=0.01)
    assert none.lots == 0 and "open-risk budget" in none.reason


async def test_executor_sizes_gold_from_broker_profit_not_tick_value(tmp_path):
    gw = FakeGateway(symbols={"XAUUSD": gold_ns()})
    db = Database(tmp_path / "t.db")
    ex = Executor(gold_settings(), gw, RunState(db, tmp_path / "k"), db)
    r = await ex.size("XAUUSD", "buy", 4000.0, 3984.0, GOLD, 100_000, 1.0, max_risk_pct=3.0)
    assert r.lots == 0.62  # tick_value 0.1 would have given 6.25 lots


# Config ----------------------------------------------------------------------------------
def test_gold_config_values_and_hard_limits():
    s, h = real_load_settings()  # the real config/settings.yaml, not the test baseline
    r = s.risk
    assert s.mode == "auto" and s.display_name == "Gold Bot" and s.symbols == ["XAUUSD"]
    assert s.account_type == "demo" and s.allow_live is False
    assert (r.max_open_positions, r.max_positions_per_symbol, r.max_total_open_risk_pct) == (6, 6, 5.0)
    # 5,000 USD demo, client rules of 2 Dec 2026: 2% risk, Jev up to 2.5%, 5% day / 30% total; 0.01 lot (24 Dec)
    assert (r.risk_per_trade_pct, s.ai.max_risk_pct, r.max_lots, r.max_lots_per_1000_equity) == (2.0, 2.5, 0.01, 0.1)
    assert (r.max_daily_loss_pct, r.max_total_drawdown_pct, s.backtest.initial_balance) == (5.0, 30.0, 5000)
    assert (r.max_trades_per_day, r.max_losses_in_row_per_day, r.max_losses_per_week) == (8, 3, 8)
    assert (h.risk_per_trade_pct_max, h.max_lots_max) == (None, 0.5)  # ceilings removed 11 Dec 2026
    assert (h.max_daily_loss_pct_max, h.max_trades_per_day_max) == (None, None)
    tm = s.trade_management
    assert tm.partial.enabled and (tm.partial.at_r, tm.partial.fraction) == (1.5, 0.5) and tm.partial.remove_tp
    assert tm.live_trail.enabled and not tm.trailing.enabled and tm.add_ons.enabled  # 29 Dec 2026: live trailing
    assert s.ai.jev_enabled and s.ai.manage.enabled and s.ai.memory.enabled and s.news.protect_open_trades.enabled
    assert {"PPI", "Unemployment", "Retail Sales"} <= set(s.news.always_avoid)
    assert (r.max_spread_atr, r.max_spread_price, r.min_free_margin_pct) == (0.10, 0.60, 50)
    assert r.max_positions_per_currency is None and r.max_spread_points is None
    assert s.strategy.min_sl_price is None and s.strategy.min_rule_score == 1.0  # G2-selected demo setting
    assert s.news.blackout_currencies == ["USD"] and s.ai.on_outage == "approval"
    assert s.dashboard.host == "127.0.0.1" and s.dashboard.port == 8080 and not s.dashboard.remote
    assert "https://investinglive.com/feed/commodities" in s.news.rss_feeds
    for key, value in (("min_free_margin_pct", 10), ("max_lots", 0.6), ("max_lots", None)):  # ceilings left 11 Dec
        bad = s.model_copy(deep=True)
        setattr(bad.risk, key, value)
        with pytest.raises(ValueError, match=key):
            check_hard_limits(bad, h)


def test_alias_must_not_merge_symbols():
    s, _ = load_settings()
    data = s.model_dump()
    data.update(symbols=["XAUUSD", "GOLD"], symbol_alias={"XAUUSD": "GOLD"})
    with pytest.raises(ValueError, match="several symbols"):
        Settings.model_validate(data)
    assert s.broker_symbol("XAUUSD") == "XAUUSD"


def test_dashboard_secrets_are_optional():
    from fxbot.config import Secrets

    sec = Secrets(_env_file=None, dashboard_user="", dashboard_password_hash="")
    assert sec.dashboard_user is None and sec.dashboard_password_hash is None


# Symbol alias ---------------------------------------------------------------------------
def test_with_alias_is_a_no_op_for_identity():
    gw = FakeGateway()
    assert with_alias(gw, {"XAUUSD": "XAUUSD"}) is gw and with_alias(gw, {}) is gw


async def test_alias_maps_symbols_both_ways(tmp_path):
    inner = FakeGateway(symbols={"XAUUSD.m": gold_ns("XAUUSD.m")})
    inner.ticks["XAUUSD.m"] = (4000.0, 4000.3)
    gw = AliasGateway(inner, {"XAUUSD": "XAUUSD.m"})
    assert (await gw.call("symbol_info", "XAUUSD")).name == "XAUUSD"
    assert gw.call_sync("symbol_info_tick", "XAUUSD").ask == 4000.3
    assert await gw.call("order_calc_profit", mt5.ORDER_TYPE_BUY, "XAUUSD", 1.0, 4000.0, 3999.0) == -100.0
    db = Database(tmp_path / "t.db")
    ex = Executor(gold_settings(), gw, RunState(db, tmp_path / "k"), db)
    res = await ex.open_market("XAUUSD", "buy", 0.1, 3990.0, 4020.0, GOLD, "t")
    assert res.ok and inner.sent[-1]["symbol"] == "XAUUSD.m"  # broker name goes to MT5
    assert inner.positions[0].symbol == "XAUUSD.m"
    assert [p.symbol for p in await ex.our_positions()] == ["XAUUSD"]  # config name comes back
    assert gw.leverage == 100  # other attributes pass through to the wrapped gateway


# Executor: margin and netting ------------------------------------------------------------
def gold_settings(mode="auto") -> Settings:
    s, _ = load_settings()
    s = s.model_copy(deep=True)
    s.mode = mode
    return pin_test_strategy(s)


async def test_executor_refuses_when_free_margin_too_low(tmp_path):
    gw = FakeGateway(symbols={"XAUUSD": gold_ns()}, leverage=1)  # 1 lot needs ~400k margin
    gw.ticks["XAUUSD"] = (4000.0, 4000.3)
    db = Database(tmp_path / "t.db")
    ex = Executor(gold_settings(), gw, RunState(db, tmp_path / "k"), db)
    res = await ex.open_market("XAUUSD", "buy", 0.2, 3990.0, 4020.0, GOLD, "t")  # 80k margin, 20% left
    assert not res.ok and res.message.startswith("margin check") and gw.sent == [] and gw.checks == []
    assert (await ex.open_market("XAUUSD", "buy", 0.1, 3990.0, 4020.0, GOLD, "t")).ok  # 40k, 60% left


async def test_netting_account_forces_one_position(tmp_path):
    gw = FakeGateway(symbols={"XAUUSD": gold_ns()}, margin_mode=mt5.ACCOUNT_MARGIN_MODE_RETAIL_NETTING)
    gw.ticks["XAUUSD"] = (4000.0, 4000.3)
    db = Database(tmp_path / "t.db")
    s = gold_settings()
    ex = Executor(s, gw, RunState(db, tmp_path / "k"), db)
    msg = await ex.check_account_mode()
    assert "NETTING" in msg and s.risk.max_positions_per_symbol == 1
    assert (await ex.open_market("XAUUSD", "buy", 0.1, 3990.0, 4020.0, GOLD, "t")).ok
    second = await ex.open_market("XAUUSD", "buy", 0.1, 3990.0, 4020.0, GOLD, "t")
    assert not second.ok and "netting" in second.message and len(gw.positions) == 1
    # Hedging (the G0 demo account) keeps N.
    s2 = gold_settings()
    ex2 = Executor(s2, FakeGateway(), RunState(db, tmp_path / "k"), db)
    assert await ex2.check_account_mode() is None and s2.risk.max_positions_per_symbol == 5


# News ---------------------------------------------------------------------------------
def ev(minutes, ccy="USD", impact="High", title="CPI m/m"):
    return NewsEvent(datetime(2026, 11, 10, 12, 0, tzinfo=UTC) + timedelta(minutes=minutes), ccy, impact, title)


def test_usd_blackout_for_gold():
    cfg = NewsCfg(blackout_currencies=["USD"], always_avoid=["FOMC", "Powell"])
    noon = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    cal = BlackoutCalendar([ev(0), ev(120, "EUR", "High", "ECB rate decision"),
                            ev(240, "USD", "Medium", "Fed Chair Powell Speaks")], cfg)
    assert news_currencies("XAUUSD", cfg) == {"XAU", "USD"}
    assert cal.blocking_event("XAUUSD", noon - timedelta(minutes=10)).title == "CPI m/m"
    assert cal.blocking_event("XAUUSD", noon + timedelta(minutes=120)) is None  # EUR event: not gold
    assert cal.blocking_event("XAUUSD", noon + timedelta(minutes=235)) is not None  # keyword, medium impact
    assert cal.next_high_impact("USD", noon + timedelta(minutes=1)) is None  # Powell is Medium
    cny = NewsCfg(blackout_currencies=["USD", "CNY"])
    assert BlackoutCalendar([ev(0, "CNY", "High", "GDP")], cny).blocking_event("XAUUSD", noon) is not None
    assert BlackoutCalendar([ev(0, "CNY", "High", "GDP")], cny).blocking_event("EURUSD", noon) is None


def test_gold_sentiment_filter_uses_xau_and_usd():
    cfg = SentimentCfg(strong=0.6, moderate=0.3, usd_weight=0.5)
    assert symbol_score("XAUUSD", {"XAU": 0.4, "USD": -0.4}, cfg) == pytest.approx(0.6)  # weak dollar helps gold
    assert sentiment_filter("XAUUSD", "buy", {"XAU": -0.1, "USD": 0.5}, cfg).factor == 0.5  # -0.35: moderate
    assert sentiment_filter("XAUUSD", "buy", {"XAU": -0.5, "USD": 0.4}, cfg).factor == 0.0  # -0.7: strong
    assert sentiment_filter("XAUUSD", "sell", {"XAU": -0.5, "USD": 0.4}, cfg).factor == 1.0
    assert sentiment_filter("XAUUSD", "buy", {"USD": 0.8}, cfg).factor == 0.5  # USD alone: second input only
    assert sentiment_filter("XAUUSD", "buy", {"EUR": -0.9}, cfg).pair_score is None
    assert symbol_score("EURUSD", {"EUR": 0.2, "USD": 0.3}, cfg) == pytest.approx(-0.1)  # forex unchanged


@pytest.mark.parametrize("title", ["Kitco: dealers see steady demand", "Gold ETF outflows slow",
                                   "Central bank purchases hit a record", "Real yields slide after the data",
                                   "Safe-haven demand lifts precious metals"])
def test_gold_keywords(title):
    assert "XAU" in tag_currencies(title)


# Jev gold snapshot ---------------------------------------------------------------------------
def test_trading_sessions():
    at = datetime(2026, 11, 10, tzinfo=UTC)
    assert [trading_session(at.replace(hour=h)) for h in (3, 8, 13, 18, 22)] == \
        ["Asia", "London", "London and New York overlap", "New York", "Asia"]


def test_gold_context_fields():
    idx = pd.date_range("2026-11-09 20:00", periods=16, freq="1h", tz="UTC")  # server time, crosses midnight
    entry = pd.DataFrame({"open": np.arange(16) + 3990.0}, index=idx)
    assert daily_open(entry) == 3994.0  # first bar of the server day 10 Nov
    days = pd.date_range("2026-09-01", periods=60, freq="1D", tz="UTC")
    rng = np.random.default_rng(1)
    closes = 3900 + np.cumsum(rng.normal(0, 10, 60))
    daily = make_ohlc(closes, spread=15.0).set_axis(days)
    daily.iloc[-5:, daily.columns.get_loc("high")] += 60  # a volatile last week
    ctx = gold_context(gsig(entry=4010.0, atr=8.0), datetime(2026, 11, 10, 13, 0, tzinfo=UTC), entry, daily, 45,
                       {"XAU": 0.3, "USD": -0.2})
    assert ctx["session"] == "London and New York overlap"
    assert ctx["move_since_daily_open_in_ATR"] == 2.0  # (4010 - 3994) / 8 in the buy direction
    assert ctx["daily_atr_vs_20_day_average"] > 1.2 and ctx["daily_volatility_regime"] in ("elevated", "high",
                                                                                            "normal")
    assert ctx["minutes_to_next_usd_high_impact_news"] == 45
    assert (ctx["gold_sentiment"], ctx["usd_sentiment"]) == (0.3, -0.2)
    bare = gold_context(gsig("sell", 4010.0, 4026.0, 3978.0), datetime(2026, 11, 10, 3, tzinfo=UTC))
    assert bare["daily_volatility_regime"] == "unknown" and bare["gold_sentiment"] == "not available"


# Jump detector -------------------------------------------------------------------------------
def test_jump_detector_ignores_the_daily_break_reopen():
    jd = JumpDetector(3.0, 60)
    t0 = datetime(2026, 11, 11, 1, 0, 10, tzinfo=UTC)
    # Reopen artefact: 40 USD spike inside the quiet window -> nothing, and the window restarts.
    assert jd.feed("XAUUSD", t0, 4000.0, 8.0, quiet=True) is None
    assert jd.feed("XAUUSD", t0 + timedelta(seconds=5), 4040.0, 8.0, quiet=True) is None
    assert jd.feed("XAUUSD", t0 + timedelta(seconds=10), 4041.0, 8.0) is None  # first normal tick: no history
    ev_ = jd.feed("XAUUSD", t0 + timedelta(seconds=20), 4070.0, 8.0)  # real jump after the window
    assert ev_ is not None and ev_.move == pytest.approx(29.0)


# Telegram ------------------------------------------------------------------------------------
def test_pair_arguments_default_to_xauusd():
    assert parse_manual_args([], "XAUUSD", 1.0) == ("XAUUSD", 1.0)
    assert parse_manual_args(["0.5"], "XAUUSD", 1.0) == ("XAUUSD", 0.5)
    assert parse_manual_args(["eurusd", "0.3"], "XAUUSD", 1.0) == ("EURUSD", 0.3)
    with pytest.raises(ValueError):
        parse_manual_args(["XAUUSD", "x"], "XAUUSD", 1.0)
    assert parse_testsignal_args(["buy"], "XAUUSD") == ("XAUUSD", "buy", False)
    assert parse_testsignal_args(["sell", "noai"], "XAUUSD") == ("XAUUSD", "sell", True)
    assert parse_testsignal_args(["EURUSD", "buy"], "XAUUSD") == ("EURUSD", "buy", False)
    assert parse_testsignal_args(["XAUUSD"], "XAUUSD") is None


def test_settable_whitelist_for_gold():
    s, h = load_settings()
    s = s.model_copy(deep=True)
    assert prepare_setting(s, h, "ai.on_outage", "skip").new == "skip"
    with pytest.raises(ValueError):
        prepare_setting(s, h, "ai.on_outage", "maybe")
    assert prepare_setting(s, h, "risk.max_positions_per_symbol", "3").new == 3
    with pytest.raises(ValueError, match="hard limits"):
        prepare_setting(s, h, "risk.max_total_open_risk_pct", "11")  # ceiling 10
    assert prepare_setting(s, h, "risk.min_entry_spacing_atr", "1.5").new == 1.5
    assert prepare_setting(s, h, "risk.max_spread_atr", "0.08").new == 0.08
    for old in ("risk.max_positions_per_currency", "risk.max_spread_points"):
        with pytest.raises(ValueError, match="cannot be changed"):
            prepare_setting(s, h, old, "2")


# XAUUSD pipeline end to end -------------------------------------------------------------------
GOLD_NOW = datetime(2026, 1, 6, 10, 0, tzinfo=UTC)  # Tuesday, server 12:00
SCALE = 10_000  # EURUSD test frames scaled to gold: ATR about 8 USD, price about 3,900


def to_gold(df: pd.DataFrame) -> pd.DataFrame:
    cols = ["open", "high", "low", "close", "tick_volume", "spread", "real_volume"]
    df = df[cols].copy()
    for c in ("open", "high", "low", "close"):
        df[c] = 3800 + (df[c] - 1.1) * SCALE
    return df


@pytest.fixture
def genv(tmp_path):
    gw = FakeGateway(symbols={"XAUUSD": gold_ns()})
    trend, entry = setup_frames(1)
    entry, trend = to_gold(entry), to_gold(trend)
    gw.frames[("XAUUSD", "M15")] = pd.concat([entry, entry.iloc[[-1]].set_axis(
        entry.index[[-1]] + pd.Timedelta(minutes=15))])
    gw.frames[("XAUUSD", "H1")] = pd.concat([trend, trend.iloc[[-1]].set_axis(
        trend.index[[-1]] + pd.Timedelta(minutes=15))])
    days = pd.date_range("2025-11-01", periods=61, freq="1D", tz="UTC")
    gw.frames[("XAUUSD", "D1")] = make_ohlc(3700 + np.linspace(0, 150, 61), spread=20.0).set_axis(days)
    close = float(entry["close"].iloc[-1])
    gw.ticks["XAUUSD"] = (close, close + 0.30)
    db = Database(tmp_path / "t.db")
    return gw, db, RunState(db, tmp_path / "kill.flag")


class CapturingJev(FakeJev):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.snaps = []

    async def evaluate(self, snap, session_id=None):
        self.snaps.append(snap)
        return await super().evaluate(snap, session_id)


def gold_pipeline(genv, mode="auto", jev=None, **risk):
    gw, db, state = genv
    s = gold_settings(mode)
    s.trade_management.exit_on_supertrend_flip = False
    for k, v in risk.items():
        setattr(s.risk, k, v)
    ex = Executor(s, gw, state, db)
    notifier = ConsoleNotifier()
    return Pipeline(s, db, state, MarketData(gw), ex, notifier, news=None, jev=jev), notifier


async def test_gold_pipeline_real_signal_with_gold_snapshot(genv):
    jev = CapturingJev()
    p, notifier = gold_pipeline(genv, "auto", jev)
    out = await p.on_bar_close("XAUUSD", GOLD_NOW)
    assert out.status == "opened", out.reason
    gw, db, _ = genv
    pos = gw.positions[0]
    assert pos.symbol == "XAUUSD" and pos.sl and pos.tp
    with db.session() as s:
        t = s.query(Trade).one()
        assert 900 <= t.initial_risk <= 1000  # 1% of 100k, from order_calc_profit (not the 0.1 tick_value)
    snap = jev.snaps[0]
    assert snap["session"] == "London" and snap["daily_volatility_regime"] != "unknown"
    assert snap["move_since_daily_open_in_ATR"] is not None and snap["gold_sentiment"] == "not available"
    assert any(m.startswith("OPENED XAUUSD BUY") for _, m in notifier.messages)


def _equity_with_open_profit(gw, balance=100_000.0):
    """Equity as MT5 reports it: the balance plus the open profit of every (buy) position."""
    bid = gw.ticks["XAUUSD"][0]
    gw.equity = balance + sum((bid - x.price_open) * 100 * x.volume for x in gw.positions)


async def test_gold_pipeline_several_positions_spacing_direction_and_cap(genv):
    gw, db, _ = genv
    p, _ = gold_pipeline(genv, "auto")
    bid, ask = gw.ticks["XAUUSD"]
    assert (await p.test_signal("XAUUSD", "buy", GOLD_NOW, skip_ai=True)).status == "opened"
    out = await p.test_signal("XAUUSD", "buy", GOLD_NOW, skip_ai=True)  # same price
    assert out.status == "skipped" and "ATR from the last XAUUSD entry" in out.reason
    out = await p.test_signal("XAUUSD", "sell", GOLD_NOW, skip_ai=True)
    assert out.status == "skipped" and "same_direction_only" in out.reason
    for step in (1, 2):  # move price 1.5 ATR per step: two more full-size buys
        gw.ticks["XAUUSD"] = (bid + 12 * step, ask + 12 * step)
        _equity_with_open_profit(gw)
        out = await p.test_signal("XAUUSD", "buy", GOLD_NOW, skip_ai=True)
        assert out.status == "opened", out.reason
    # Lots round down, so 3 trades use about 2.87%: the 4th only gets the small rest of the 3% cap.
    gw.ticks["XAUUSD"] = (bid + 36, ask + 36)
    _equity_with_open_profit(gw)
    out = await p.test_signal("XAUUSD", "buy", GOLD_NOW, skip_ai=True)
    assert out.status == "opened", out.reason
    with db.session() as s:
        assert s.query(Trade).order_by(Trade.id.desc()).first().initial_risk < 150
    gw.ticks["XAUUSD"] = (bid + 48, ask + 48)
    _equity_with_open_profit(gw)
    out = await p.test_signal("XAUUSD", "buy", GOLD_NOW, skip_ai=True)
    assert out.status == "skipped" and "open-risk budget" in out.reason
    assert len(gw.positions) == 4 and len({x.ticket for x in gw.positions}) == 4
    acct_ = await p.account_state(GOLD_NOW)
    assert open_risk_pct(acct_) <= 3.0


async def test_gold_pipeline_caps_size_to_remaining_budget(genv):
    gw, db, _ = genv
    p, _ = gold_pipeline(genv, "auto", max_total_open_risk_pct=1.5)
    bid, ask = gw.ticks["XAUUSD"]
    assert (await p.test_signal("XAUUSD", "buy", GOLD_NOW, skip_ai=True)).status == "opened"
    gw.ticks["XAUUSD"] = (bid + 12, ask + 12)
    assert (await p.test_signal("XAUUSD", "buy", GOLD_NOW, skip_ai=True)).status == "opened"
    with db.session() as s:
        risks = [t.initial_risk for t in s.query(Trade).order_by(Trade.id)]
    assert risks[0] > 900 and 400 <= risks[1] <= 500  # second trade only got the 0.5% left


async def test_gold_pipeline_margin_refusal(genv):
    gw, db, _ = genv
    gw.leverage = 1  # gold margin at 1:1: 0.6 lots need ~230k
    p, _ = gold_pipeline(genv, "auto")
    out = await p.test_signal("XAUUSD", "buy", GOLD_NOW, skip_ai=True)
    assert out.status == "skipped" and out.reason.startswith("margin:") and gw.sent == []


async def test_gold_pipeline_daily_break(genv):
    p, _ = gold_pipeline(genv, "auto", CapturingJev())
    in_break = datetime(2026, 1, 6, 22, 30, tzinfo=UTC)  # server 00:30
    assert (await p.on_bar_close("XAUUSD", in_break)).reason.startswith("daily break")


async def test_ai_outage_skip_switch(genv):
    gw, db, _ = genv
    p, notifier = gold_pipeline(genv, "auto", FakeJev(fail=True))
    p.s.ai.on_outage = "skip"
    out = await p.on_bar_close("XAUUSD", GOLD_NOW)
    assert out.status == "skipped" and "AI unavailable" in out.reason and notifier.cards == [] and gw.sent == []
    with db.session() as s:
        assert s.query(Signal).one().outcome_reason.startswith("AI unavailable")


async def test_ai_outage_approval_is_the_default(genv):
    p, notifier = gold_pipeline(genv, "auto", FakeJev(fail=True))
    assert (await p.on_bar_close("XAUUSD", GOLD_NOW)).status == "approval" and len(notifier.cards) == 1


async def test_multi_ticket_management_and_reconciliation(genv):
    gw, db, _ = genv
    p, notifier = gold_pipeline(genv, "auto")
    bid, ask = gw.ticks["XAUUSD"]
    assert (await p.test_signal("XAUUSD", "buy", GOLD_NOW, skip_ai=True)).status == "opened"
    gw.ticks["XAUUSD"] = (bid + 12, ask + 12)
    assert (await p.test_signal("XAUUSD", "buy", GOLD_NOW, skip_ai=True)).status == "opened"
    first, second = gw.positions
    # A third bot position the DB never saw (e.g. crash after order_send): reconcile picks it up.
    gw.positions.append(type(first)(**{**vars(first), "ticket": 999, "price_open": first.price_open + 30,
                                       "sl": first.price_open - 100}))
    mgr = LiveManager(p.s, db, MarketData(gw), p.ex, notifier, p.spec)
    assert await mgr.reconcile() == [999]
    assert await mgr.reconcile() == []
    # Price reaches 1.2R for the first ticket only.
    up = first.price_open + 1.2 * (first.price_open - first.sl)
    df = gw.frames[("XAUUSD", "M15")]
    df.iloc[-2, df.columns.get_loc("close")] = up
    df.iloc[-2, df.columns.get_loc("high")] = up + 1
    gw.ticks["XAUUSD"] = (up, up + 0.3)
    actions = await mgr.manage_symbol("XAUUSD", datetime.now(UTC))
    moved = [a for a in actions if "breakeven" in a]
    assert len(moved) == 1 and str(first.ticket) in moved[0], actions
    assert first.sl > first.price_open and second.sl < second.price_open
    # Breakeven frees the first ticket's open risk.
    acct_ = await p.account_state(GOLD_NOW)
    risks = {o.ticket: o.risk_pct for o in acct_.open_positions}
    assert risks[first.ticket] == 0 and risks[second.ticket] > 0.5
    # Broker closes only the second ticket: only it is synced.
    gw.broker_close(second.ticket, second.sl)
    closed = await mgr.sync_closed()
    assert [t.ticket for t in closed] == [second.ticket]
    with db.session() as s:
        open_rows = s.query(Trade).filter(Trade.closed_at.is_(None)).all()
        assert sorted(t.ticket for t in open_rows) == sorted([first.ticket, 999])
