from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

import fxbot.config as _config

_real_load_settings = _config.load_settings
real_load_settings = _real_load_settings  # for tests that check the real config files


def _load_settings_for_tests(*args, **kwargs):
    """config/settings.yaml is the live tuning (on this branch: the London breakout demo). The tests were written
    for the pullback rules with breakeven, Supertrend exit, 24 h and the AI checks on, so pin those here. Tests
    that need other values set them explicitly."""
    s, h = _real_load_settings(*args, **kwargs)
    s.strategy.rule_set = "pullback"
    s.ai.jev_enabled = s.ai.sentiment_enabled = True
    s.risk.max_lots_per_1000_equity = None
    tm = s.trade_management
    tm.breakeven_at_r, tm.max_trade_duration_hours, tm.exit_on_supertrend_flip = 1.0, 24, True
    # 18 Nov 2026 the live tuning moved to a 5,000 USD account (5% risk, 0.5 lot cap, book half + trailing stop,
    # add-ons, Jev minding open trades). The older tests keep the 100k / 1% / fixed SL-TP world they were written
    # for; the new behaviour has its own tests (test_demo_5k.py, which uses the real values).
    r = s.risk
    r.risk_per_trade_pct, r.max_daily_loss_pct, r.max_total_drawdown_pct = 1.0, 3.0, 10.0
    r.max_total_open_risk_pct = 3.0
    r.max_lots = r.manual_max_lots = None
    h.max_lots_max = None
    tm.trailing.enabled, tm.trailing.atr_mult = False, 1.5
    tm.partial.enabled = tm.add_ons.enabled = False
    s.ai.max_risk_pct = None
    s.ai.manage.enabled = False
    s.news.protect_open_trades.enabled = False
    s.backtest.initial_balance = 100_000
    s.strategy.crossover.enabled = False  # demo experiment, tested in test_demo_5k.py
    s.strategy.crossover_m5.enabled = False  # 24 Dec 2026, tested in test_crossover_m5.py
    s.strategy.daily_min.enabled = False  # daily minimum trade (3 Dec 2026), tested in test_daily_min.py
    for setup in s.strategy.setups.values():  # price-action setups (16 Dec 2026), tested in test_setups.py
        setup.enabled = False
    # 2 Dec 2026 client precaution rules (EMA 9 / 36 / 200 + MACD + RSI checks, retest entries, profit lock, 3 trades a
    # day, 2-in-a-row and weekly loss rules) are tested in test_client_rules.py; the older tests keep the old world.
    s.strategy.ema.fast, s.strategy.ema.slow = 21, 50
    s.strategy.filters.enabled = s.strategy.retest.enabled = False
    tm.lock_profit.enabled = False
    r.max_trades_per_day = 5
    r.max_losses_in_row_per_day = r.max_losses_per_week = None
    h.max_daily_loss_pct_max, h.max_trades_per_day_max = 15.0, 15
    h.max_losses_in_row_per_day_max = h.max_losses_per_week_max = None
    # 11 Dec 2026: the real hard_limits.yaml has no ceilings for these; the older tests keep the old ceilings so the
    # ceiling mechanism itself stays tested (the real config is checked in test_client_rules.py).
    h.risk_per_trade_pct_max, h.max_total_drawdown_pct_max, h.max_total_open_risk_pct_max = 10.0, 30.0, 10.0
    h.max_open_positions_max = h.max_positions_per_symbol_max = 6
    h.max_spread_atr_max = 0.5
    r.max_open_positions = r.max_positions_per_symbol = 5
    # 29 Dec 2026: scale-in limits, live trailing stop and consolidation booking are tested in test_scale_in_trail.py.
    r.max_bot_positions = r.max_total_bot_lots = h.max_total_bot_lots_max = None
    r.scale_in_only_in_profit = tm.live_trail.enabled = tm.consolidation.enabled = False
    return s, h


_config.load_settings = _load_settings_for_tests  # before the test modules import it


def make_ohlc(closes, spread: float = 0.0005, volume=None) -> pd.DataFrame:
    closes = np.asarray(closes, dtype=float)
    opens = np.concatenate([[closes[0]], closes[:-1]])
    highs = np.maximum(opens, closes) + spread
    lows = np.minimum(opens, closes) - spread
    idx = pd.date_range("2026-01-01", periods=len(closes), freq="15min", tz="UTC")
    vol = np.full(len(closes), 100) if volume is None else np.asarray(volume)
    return pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "tick_volume": vol, "spread": 10,
         "real_volume": 0},
        index=idx,
    )


@pytest.fixture
def trend_up_then_down() -> pd.DataFrame:
    up = np.linspace(1.1000, 1.1300, 120)
    down = np.linspace(1.1300, 1.0950, 120)
    noise = 0.0003 * np.sin(np.arange(240) / 2.0)
    return make_ohlc(np.concatenate([up, down]) + noise)


def pin_test_strategy(s):
    """Pin the strategy values the synthetic setups were built for (score 0.8 = 2 of 3 safety checks, min stop
    0.5 ATR), so pipeline tests don't break when the live tuning in config/settings.yaml changes."""
    s.strategy.min_rule_score = 0.8
    s.strategy.min_sl_atr = 0.5
    return s
