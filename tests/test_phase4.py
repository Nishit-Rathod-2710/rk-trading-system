from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest
from conftest import make_ohlc

from fxbot.backtest.engine import Backtester, SymbolData, server_session, trades_frame
from fxbot.backtest.metrics import drawdown_stats, split_in_out, summarize
from fxbot.config import NewsCfg, TradeMgmtCfg, load_settings
from fxbot.indicators import add_indicators
from fxbot.mt5.market_data import SymbolSpec
from fxbot.news.calendar import BlackoutCalendar, NewsEvent, parse_forexfactory
from fxbot.news.history import fomc_events, historical_events, nfp_events
from fxbot.timeutil import server_offset, server_to_utc, utc_to_server
from fxbot.trading.management import Bar, Decision, Position, apply_decision_sl, intrabar_exit, on_bar_close


# Server time ------------------------------------------------------------------
def test_server_time_is_new_york_plus_7():
    winter = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    summer = datetime(2026, 7, 9, 12, 0, tzinfo=UTC)
    assert server_offset(winter) == timedelta(hours=2)
    assert server_offset(summer) == timedelta(hours=3)
    # US already on DST but Europe not yet (mid March): still NY + 7 = UTC+3
    assert server_offset(datetime(2026, 3, 16, 12, 0, tzinfo=UTC)) == timedelta(hours=3)
    s = utc_to_server(winter)
    assert s.hour == 14 and server_to_utc(s) == winter


# News -------------------------------------------------------------------------
def ev(minutes_from_noon: int, ccy="USD", impact="High", title="CPI m/m"):
    return NewsEvent(datetime(2026, 11, 10, 12, 0, tzinfo=UTC) + timedelta(minutes=minutes_from_noon), ccy, impact,
                     title)


def test_blackout_window_and_currency_match():
    cal = BlackoutCalendar([ev(0), ev(0, "JPY", "Low", "Bank holiday")], NewsCfg())
    noon = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    assert cal.blocking_event("EURUSD", noon - timedelta(minutes=29)) is not None
    assert cal.blocking_event("EURUSD", noon - timedelta(minutes=31)) is None
    assert cal.blocking_event("EURUSD", noon + timedelta(minutes=30)) is not None
    assert cal.blocking_event("EURUSD", noon + timedelta(minutes=31)) is None
    assert cal.blocking_event("EURGBP", noon) is None
    assert len(cal.events) == 1  # low-impact event dropped
    blocked, desc = cal.blocker_at(noon - timedelta(minutes=10))("USDJPY")
    assert blocked and "in 10 min" in desc


def test_always_avoid_keyword_even_if_medium():
    cal = BlackoutCalendar([ev(0, impact="Medium", title="FOMC Member Speaks")], NewsCfg(always_avoid=["FOMC"]))
    assert len(cal.events) == 1


def test_parse_forexfactory_offsets_to_utc():
    items = [{"title": "CPI m/m", "country": "USD", "date": "2026-11-10T08:30:00-05:00", "impact": "High"}]
    e = parse_forexfactory(items)[0]
    assert e.time == datetime(2026, 11, 10, 13, 30, tzinfo=UTC)


def test_nfp_first_friday_and_fomc():
    n = nfp_events(date(2026, 1, 1), date(2026, 3, 31))
    assert [e.time.date() for e in n] == [date(2026, 1, 2), date(2026, 2, 6), date(2026, 3, 6)]
    assert n[1].time.hour == 13 and n[1].time.minute == 30  # 08:30 New York in winter
    f = fomc_events(date(2026, 1, 1), date(2026, 12, 31))
    assert len(f) == 8 and f[0].time.hour == 19  # 14:00 New York in winter


def test_historical_events_describe_source(tmp_path):
    events, src = historical_events(date(2026, 1, 1), date(2026, 2, 28), tmp_path)
    assert "approximate" in src and events


# Trade management -----------------------------------------------------------
T0 = datetime(2026, 11, 10, 10, 0, tzinfo=UTC)


def pos(direction="buy"):
    if direction == "buy":
        return Position("EURUSD", "buy", 1.1000, 1.0980, 1.1040, 1.0, T0, 200.0)
    return Position("EURUSD", "sell", 1.1000, 1.1020, 1.0960, 1.0, T0, 200.0)


def bar(o, h, low, c, spread=0.0001, st=0, atr=0.001):
    return Bar(T0, o, h, low, c, spread, st, atr)


def test_buy_sl_first_when_both_touched():
    e = intrabar_exit(pos(), bar(1.1000, 1.1045, 1.0975, 1.1010))
    assert e.reason == "sl" and e.price == 1.0980


def test_buy_tp_and_gap_fills_at_open():
    assert intrabar_exit(pos(), bar(1.1000, 1.1045, 1.0990, 1.1040)).reason == "tp"
    gap = intrabar_exit(pos(), bar(1.0970, 1.0990, 1.0960, 1.0985))
    assert gap.reason == "sl" and gap.price == 1.0970


def test_sell_exits_use_ask():
    # bid high 1.10195 + spread 0.0001 = ask 1.10205 >= SL 1.1020
    assert intrabar_exit(pos("sell"), bar(1.1000, 1.10195, 1.0990, 1.0995)).reason == "sl"
    # bid low 1.0958 + spread = ask 1.0959 <= TP 1.0960
    assert intrabar_exit(pos("sell"), bar(1.1000, 1.1005, 1.0958, 1.0970)).reason == "tp"


def test_breakeven_then_labelled_exit():
    p = pos()
    cfg = TradeMgmtCfg(breakeven_at_r=1.0, exit_on_supertrend_flip=False)
    d = on_bar_close(p, bar(1.1000, 1.1025, 1.0999, 1.1021), T0 + timedelta(minutes=15), cfg, be_buffer=0.0001)
    assert d.new_sl == pytest.approx(1.1001) and d.sl_reason == "breakeven"
    apply_decision_sl(p, d, T0)
    assert p.breakeven_done
    assert intrabar_exit(p, bar(1.1010, 1.1012, 1.0995, 1.1000)).reason == "breakeven"


def test_time_and_supertrend_exits():
    cfg = TradeMgmtCfg(max_trade_duration_hours=24)
    assert on_bar_close(pos(), bar(1.1, 1.1, 1.1, 1.1), T0 + timedelta(hours=24), cfg).close_reason == "time"
    assert on_bar_close(pos(), bar(1.1, 1.1, 1.1, 1.1, st=-1), T0 + timedelta(hours=1), cfg).close_reason == \
        "supertrend_flip"
    assert on_bar_close(pos(), bar(1.1, 1.1, 1.1, 1.1, st=1), T0 + timedelta(hours=1), cfg) == Decision()


def test_trailing_only_after_breakeven_and_only_tightens():
    cfg = TradeMgmtCfg(breakeven_at_r=1.0, exit_on_supertrend_flip=False, trailing={"enabled": True, "atr_mult": 1.0})
    p = pos()
    p.breakeven_done, p.sl = True, 1.1001
    d = on_bar_close(p, bar(1.1030, 1.1035, 1.1028, 1.1030, atr=0.001), T0 + timedelta(hours=1), cfg)
    assert d.sl_reason == "trailing" and d.new_sl == pytest.approx(1.1020)
    p.sl = 1.1025
    assert on_bar_close(p, bar(1.1030, 1.1035, 1.1028, 1.1030), T0 + timedelta(hours=1), cfg).new_sl is None


# Metrics ----------------------------------------------------------------------
def test_summary_metrics():
    t = pd.DataFrame({
        "pnl": [200.0, -100.0, -100.0, 300.0],
        "r": [2.0, -1.0, -1.0, 3.0],
        "entry_time": pd.date_range("2026-01-01", periods=4, freq="7D", tz="UTC"),
    })
    t["exit_time"] = t["entry_time"] + pd.Timedelta(hours=2)
    eq = pd.Series([100_000, 100_200, 100_100, 100_000, 100_300.0],
                   index=pd.date_range("2026-01-01", periods=5, freq="7D", tz="UTC"))
    m = summarize(t, eq, 100_000)
    assert m["win_rate"] == 0.5 and m["profit_factor"] == pytest.approx(2.5)
    assert m["expectancy_r"] == pytest.approx(0.75) and m["max_consecutive_losses"] == 2
    assert drawdown_stats(eq)["max_drawdown_pct"] == pytest.approx(200 / 100_200 * 100)
    ins, outs, cut = split_in_out(t, eq, 0.5, 100_000)
    assert ins["trades"] + outs["trades"] == 4


def test_server_session_mapping():
    assert server_session(pd.Timestamp("2026-11-10 10:00", tz="UTC")) == "London"  # server 10:00 = 08:00 UTC


# Engine end to end ------------------------------------------------------------
def test_engine_runs_and_is_consistent():
    s, _ = load_settings()
    s = s.model_copy(deep=True)
    s.strategy.min_rule_score = 0.6
    s.risk.session.friday_cutoff_hour = 23
    s.strategy.min_sl_price = None  # gold floor in USD; this synthetic market is EURUSD
    s.risk.max_positions_per_symbol = 1  # this test checks the one-position-at-a-time invariant
    rng = np.random.default_rng(7)
    # Warm-up drift, then repeated cycles of impulse leg / Fibonacci pullback / trigger / follow-through.
    cycle = np.concatenate([np.linspace(0, 0.0080, 16)[1:], 0.0080 - np.linspace(0, 0.0040, 9)[1:],
                            [0.0052], 0.0052 + np.linspace(0, 0.0030, 21)[1:]])
    parts, level = [1.10 + np.linspace(0, 0.0060, 300)], 1.106
    for _ in range(50):
        parts.append(level + cycle)
        level += cycle[-1] * (1 if rng.random() > 0.3 else -0.5)
    closes = np.concatenate(parts) + rng.normal(0, 0.00005, sum(len(p) for p in parts))
    n = len(closes)
    entry = make_ohlc(closes, spread=0.0002, volume=rng.integers(80, 200, n))
    entry.index = pd.date_range("2026-01-05", periods=n, freq="15min", tz="UTC")
    entry = entry[entry.index.day_of_week < 5]
    trend = entry.resample("1h").agg({"open": "first", "high": "max", "low": "min", "close": "last",
                                      "tick_volume": "sum", "spread": "last", "real_volume": "sum"}).dropna()
    spec = SymbolSpec("EURUSD", 5, 0.00001, 0.00001, 1.0, 0.01, 100.0, 0.01, 0, 1, 100_000, "EUR", "USD", True)
    data = {"EURUSD": SymbolData(spec, add_indicators(entry, s.strategy), add_indicators(trend, s.strategy))}
    r = Backtester(s, data, enforce_kill_switch=False).run()
    tf = trades_frame(r.trades)
    assert len(r.equity) == len(entry)
    assert len(tf) >= 2, "synthetic data should produce trades for the invariant checks"
    if len(tf):
        assert (tf["exit_time"] > tf["entry_time"]).all()
        # Balance identity: final equity = initial + sum of P/L
        assert r.equity.iloc[-1] == pytest.approx(s.backtest.initial_balance + tf["pnl"].sum())
        # One position at a time per symbol: no overlapping trades
        nxt, prev = tf["entry_time"].iloc[1:].reset_index(drop=True), tf["exit_time"].iloc[:-1].reset_index(drop=True)
        assert (nxt >= prev).all()
        # Risk per trade never above budget at entry (1% of 100k plus rounding slack)
        assert (tf["risk_amount"] <= 1000 * 1.2).all()
