from __future__ import annotations

from datetime import datetime, time, timedelta

import pandas as pd
import pytest

from fxbot.config import RiskCfg, SessionCfg
from fxbot.mt5.market_data import SymbolSpec
from fxbot.risk.limits import (
    AccountState,
    OpenPosition,
    check_account,
    check_new_trade,
    daily_loss_pct,
    session_block,
    total_drawdown_pct,
)
from fxbot.risk.sizing import position_size, tick_value_at
from fxbot.risk.verification import verify
from fxbot.strategy.signal import CandidateSignal

EURUSD = SymbolSpec("EURUSD", 5, 0.00001, 0.00001, 1.0, 0.01, 100.0, 0.01, 0, 1, 100_000, "EUR", "USD", True)
USDJPY = SymbolSpec("USDJPY", 3, 0.001, 0.001, 0.6328, 0.01, 100.0, 0.01, 0, 1, 100_000, "USD", "JPY", True)


# Sizing -----------------------------------------------------------------------
def test_eurusd_size_one_percent():
    r = position_size(100_000, 1.0, 0.0020, EURUSD)  # 200 ticks * 1 USD = 200 USD per lot
    assert r.lots == 5.0 and r.risk_amount == pytest.approx(1000)


def test_usdjpy_size_rounds_down():
    r = position_size(100_000, 1.0, 0.300, USDJPY)  # 300 ticks * 0.6328 = 189.84 per lot
    assert r.lots == 5.26
    assert r.risk_amount <= 1000


def test_half_size_factor():
    assert position_size(100_000, 1.0, 0.0020, EURUSD, size_factor=0.5).lots == 2.5


def test_min_lot_too_risky_returns_zero():
    r = position_size(100, 1.0, 0.0200, EURUSD)  # budget 1 USD, min lot risks 20 USD
    assert r.lots == 0 and "min lot" in r.reason


def test_invalid_sl():
    assert position_size(100_000, 1.0, 0, EURUSD).lots == 0


def test_tick_value_from_price():
    assert tick_value_at(EURUSD, 1.12) == pytest.approx(1.0)
    assert tick_value_at(USDJPY, 158.0) == pytest.approx(100 / 158.0)


# Limits -----------------------------------------------------------------------
CFG = RiskCfg()
NOW = datetime(2026, 11, 10, 12, 0)


def acct(**kw) -> AccountState:
    base = dict(equity=100_000, day_start_equity=100_000, peak_equity=100_000, initial_equity=100_000,
                trades_today=0)
    base.update(kw)
    return AccountState(**base)


def test_drawdown_and_daily_loss_math():
    a = acct(equity=97_000, day_start_equity=99_000, peak_equity=104_000)
    assert daily_loss_pct(a) == pytest.approx(2000 / 99_000 * 100)
    assert total_drawdown_pct(a) == pytest.approx(7000 / 104_000 * 100)


def test_total_drawdown_triggers_kill_switch():
    r = check_account(acct(equity=89_900), CFG)
    assert not r.ok and r.action == "kill_switch"


def test_daily_loss_pauses_until_tomorrow():
    r = check_account(acct(equity=96_900), CFG)
    assert not r.ok and r.action == "pause_until_tomorrow"


def test_trade_count_and_open_position_caps():
    assert not check_account(acct(trades_today=5), CFG).ok
    opens = [OpenPosition(s, "buy", s[:3], s[3:]) for s in ("EURUSD", "GBPUSD", "AUDCAD", "USDJPY", "NZDCHF")]
    assert not check_account(acct(open_positions=opens), CFG).ok  # default N = 5
    assert check_account(acct(open_positions=opens[:4]), CFG).ok


def test_forex_one_per_symbol_and_currency_exposure():
    """The old forex rules are still available by configuration (gold runs with them off)."""
    cfg = RiskCfg(max_positions_per_symbol=1, max_positions_per_currency=2)
    opens = [OpenPosition("EURUSD", "buy", "EUR", "USD")]
    assert not check_new_trade(acct(open_positions=opens), "EURUSD", "EUR", "USD", cfg, NOW).ok
    opens = [OpenPosition("EURUSD", "buy", "EUR", "USD"), OpenPosition("GBPUSD", "buy", "GBP", "USD")]
    r = check_new_trade(acct(open_positions=opens), "USDJPY", "USD", "JPY", cfg, NOW)
    assert not r.ok and "USD" in r.reason
    assert check_new_trade(acct(open_positions=opens[:1]), "USDJPY", "USD", "JPY", cfg, NOW).ok
    assert check_new_trade(acct(open_positions=opens), "USDJPY", "USD", "JPY", CFG, NOW).ok  # off by default


def test_loss_streak_cooldown():
    a = acct(consecutive_losses=3, last_loss_time=NOW - timedelta(minutes=30))
    assert not check_new_trade(a, "EURUSD", "EUR", "USD", CFG, NOW).ok
    a.last_loss_time = NOW - timedelta(minutes=121)
    assert check_new_trade(a, "EURUSD", "EUR", "USD", CFG, NOW).ok


def test_session_blocks():
    s = SessionCfg(rollover_start=time(23, 45), rollover_end=time(0, 30), friday_cutoff_hour=20)
    assert session_block(datetime(2026, 11, 10, 23, 50), s) == "rollover window"
    assert session_block(datetime(2026, 11, 11, 0, 15), s) == "rollover window"
    assert session_block(datetime(2026, 11, 13, 20, 5), s).startswith("Friday")
    assert session_block(datetime(2026, 11, 14, 12, 0), s) == "weekend"
    assert session_block(datetime(2026, 11, 16, 0, 45), s).startswith("Monday")
    assert session_block(datetime(2026, 11, 10, 12, 0), s) is None


# Verification -----------------------------------------------------------------
def sig(direction="buy", entry=1.1000, sl=1.0980, tp=1.1040, **ctx) -> CandidateSignal:
    return CandidateSignal("EURUSD", "M15", direction, pd.Timestamp("2026-11-10", tz="UTC"), entry, sl, tp,
                           atr=0.0010, rule_score=0.8, context=ctx)


def test_verify_passes_clean_signal():
    v = verify(sig(), EURUSD, CFG, spread_points=5)
    assert v.passed, v.failures


def test_verify_rejects_poor_reward_risk_and_spread():
    v = verify(sig(tp=1.1020), EURUSD, CFG, spread_points=25)
    assert not v.passed
    assert any("reward:risk" in f for f in v.failures) and any("spread" in f for f in v.failures)


def test_verify_rejects_nearby_opposing_sr_and_trendline():
    assert not verify(sig(opposing_sr=1.1010), EURUSD, CFG, 5).passed  # 0.5R away
    assert verify(sig(opposing_sr=1.1030), EURUSD, CFG, 5).passed  # 1.5R away
    assert not verify(sig(resistance_line=1.1015), EURUSD, CFG, 5).passed
    assert not verify(sig(support_line=1.1005), EURUSD, CFG, 5).passed  # price below support


def test_verify_short_mirror():
    s = sig("sell", entry=1.1000, sl=1.1020, tp=1.0960, opposing_sr=1.0990)
    assert not verify(s, EURUSD, CFG, 5).passed
    s = sig("sell", entry=1.1000, sl=1.1020, tp=1.0960, resistance_line=1.1010)
    assert verify(s, EURUSD, CFG, 5).passed


def test_verify_news_blocker_and_stops_level():
    v = verify(sig(), EURUSD, CFG, 5, news_blocker=lambda s: (True, "USD CPI in 20 min"))
    assert not v.passed and "CPI" in v.failures[0]
    wide_stops = SymbolSpec(**{**EURUSD.__dict__, "stops_level": 300})
    assert not verify(sig(), wide_stops, CFG, 5).passed


def test_entry_utc_window():
    s = SessionCfg(entry_utc_start=7, entry_utc_end=17)
    # Server time is UTC+2 in November: server 10:00 = 08:00 UTC (inside), server 20:00 = 18:00 UTC (outside)
    assert session_block(datetime(2026, 11, 10, 10, 0), s) is None
    assert session_block(datetime(2026, 11, 10, 20, 0), s).startswith("outside entry hours")
    assert session_block(datetime(2026, 11, 10, 8, 30), s).startswith("outside entry hours")  # 06:30 UTC


def test_min_lot_multiple_lets_min_lot_through_within_twice_the_budget():
    from fxbot.risk.sizing import size_from_loss_per_lot

    # equity 5,000, 0.25% budget = 12.5; the min lot risks 21 per 0.01 lot (loss per lot 2,100)
    strict = size_from_loss_per_lot(5000, 0.25, 2100.0, EURUSD)
    assert strict.lots == 0 and "min lot" in strict.reason
    ok = size_from_loss_per_lot(5000, 0.25, 2100.0, EURUSD, min_lot_multiple=2.0)
    assert ok.lots == EURUSD.volume_min and ok.risk_amount == 21.0
    too_big = size_from_loss_per_lot(5000, 0.25, 3000.0, EURUSD, min_lot_multiple=2.0)  # 30 > 2 x 12.5
    assert too_big.lots == 0
    capped = size_from_loss_per_lot(5000, 2.0, 2100.0, EURUSD, max_risk_pct=0.25, min_lot_multiple=2.0)
    assert capped.lots == 0  # the open-risk budget stays strict
