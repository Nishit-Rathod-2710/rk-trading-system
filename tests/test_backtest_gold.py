"""G2 backtester upgrades: swap, several positions per symbol, open-risk cap, entry spacing.

The rule engine is replaced by a stub that emits a buy (or sell) on chosen bars, on a flat synthetic XAUUSD H1
market where no SL or TP is ever touched, so every position stays open until the end of the test and the caps
and swap can be checked exactly.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

import fxbot.backtest.engine as engine
from fxbot.backtest.engine import Backtester, SymbolData, trades_frame
from fxbot.backtest.metrics import summarize
from fxbot.config import SessionCfg, load_settings
from fxbot.mt5.market_data import SymbolSpec
from fxbot.strategy.signal import CandidateSignal, RuleResult

SPEC = SymbolSpec("XAUUSD", 2, 0.01, 0.01, 1.0, 0.01, 100.0, 0.01, 0, 3, 100.0, "XAU", "USD", True)
PRICE, ATR = 2000.0, 10.0


def _market(start: str, end: str) -> pd.DataFrame:
    idx = pd.date_range(start, end, freq="1h", tz="UTC", inclusive="left")
    idx = idx[idx.day_of_week < 5]
    n = len(idx)
    return pd.DataFrame({"open": PRICE, "high": PRICE + 0.5, "low": PRICE - 0.5, "close": PRICE,
                         "tick_volume": 100, "spread": 20, "st_dir": np.ones(n, dtype=int), "atr": ATR,
                         "ema_fast": PRICE, "ema_slow": PRICE, "ema_trend": PRICE}, index=idx)


def _settings(**risk):
    s, _ = load_settings()
    s = s.model_copy(deep=True)
    s.timeframes.entry, s.timeframes.trend = "H1", "H4"
    s.risk.session = SessionCfg(friday_cutoff_hour=23, monday_start_hour=0)
    s.risk.max_trades_per_day = 50
    s.risk.max_open_positions = 5
    s.risk.max_positions_per_symbol = 5
    s.risk.max_total_open_risk_pct = 100.0
    s.risk.min_entry_spacing_atr = 0.0
    s.risk.max_daily_loss_pct = 50
    s.risk.max_total_drawdown_pct = 50
    for k, v in risk.items():
        setattr(s.risk, k, v)
    s.strategy.min_sl_price = 5.0
    s.trade_management.max_trade_duration_hours = 10_000
    s.trade_management.breakeven_at_r = 100.0
    s.trade_management.exit_on_supertrend_flip = False
    return s


@pytest.fixture
def stub_rules(monkeypatch):
    """Install a stub rule engine. ``when(bar_time)`` returns "buy", "sell" or None; ``entries`` gives the signal
    entry price per bar (defaults to the flat price)."""

    def install(when, entries=None):
        def fake_evaluate(symbol, trend, entry, cfg, tf):
            t = entry.index[-1]
            side = when(t)
            if side is None:
                return RuleResult(None, "stub: no signal")
            px = (entries or {}).get(t, PRICE)
            sign = 1 if side == "buy" else -1
            sig = CandidateSignal(symbol, tf, side, t, px, px - sign * ATR, px + sign * 3 * ATR, ATR, 1.0,
                                  context={"leg_id": f"leg-{t.isoformat()}"})
            return RuleResult(sig)

        monkeypatch.setattr(engine, "evaluate", fake_evaluate)
        monkeypatch.setattr(Backtester, "_prefilter", lambda self, d: np.ones(len(d.entry), dtype=bool))

    return install


def _run(s, df, start=None, end=None):
    data = {"XAUUSD": SymbolData(SPEC, df, df)}
    r = Backtester(s, data, enforce_kill_switch=False, start=start, end=end).run()
    return r, trades_frame(r.trades)


def test_positions_per_symbol_cap(stub_rules):
    df = _market("2025-12-01", "2025-12-27")
    first = df.index[310]
    stub_rules(lambda t: "buy" if t >= first else None)
    r, tf = _run(_settings(max_positions_per_symbol=3), df)
    assert len(tf) == 3  # nothing ever exits, so the cap is the number of trades
    assert (tf["exit_reason"] == "end_of_test").all()
    assert r.rejects["limit: # open XAUUSD positions, limit #"] > 0
    # Balance identity still holds with swap inside the P/L
    assert r.equity.iloc[-1] == pytest.approx(r.initial_balance + tf["pnl"].sum())


def test_open_risk_cap_shrinks_then_blocks(stub_rules):
    df = _market("2025-12-01", "2025-12-27")
    first = df.index[310]
    stub_rules(lambda t: "buy" if t >= first else None)
    r, tf = _run(_settings(max_total_open_risk_pct=2.5), df)
    assert len(tf) == 3
    full, full2, third = tf["risk_amount"].tolist()
    assert full == pytest.approx(1000, rel=0.02) and full2 == pytest.approx(1000, rel=0.02)
    assert 400 < third < 520  # only about 0.5% of the 2.5% budget was left
    assert tf["risk_amount"].sum() <= 2500 * 1.001
    assert r.decisions["opened smaller (open-risk cap)"] == 1
    assert r.decisions["skipped: size 0 at fill"] > 0  # the 0.01% left cannot buy the minimum lot


def test_entry_spacing_and_same_direction(stub_rules):
    df = _market("2025-12-01", "2025-12-27")
    t0, t1, t2, t3 = df.index[310], df.index[312], df.index[314], df.index[316]
    sides = {t0: "buy", t1: "buy", t2: "sell", t3: "buy"}
    entries = {t0: PRICE, t1: PRICE + 0.5 * ATR, t2: PRICE, t3: PRICE - 1.2 * ATR}
    stub_rules(sides.get, entries)
    r, tf = _run(_settings(min_entry_spacing_atr=1.0, same_direction_only=True), df)
    # t1 too close (0.5 ATR), t2 opposite direction, t3 far enough (1.2 ATR)
    assert len(tf) == 2 and set(tf["direction"]) == {"buy"}
    assert any(k.startswith("limit: entry only") for k in r.rejects)
    assert any("same_direction_only" in k for k in r.rejects)


@pytest.mark.parametrize("signal_at, end, side, nights", [
    ("2025-12-16 08:00", "2025-12-19 12:00", "buy", 5),   # Tue, Wed (x3), Thu nights
    ("2025-12-18 08:00", "2025-12-23 12:00", "buy", 3),   # Thu, Fri, Mon nights; no swap Sat and Sun
    ("2025-12-16 08:00", "2025-12-19 12:00", "sell", 5),
    ("2025-12-16 08:00", "2025-12-16 20:00", "buy", 0),   # closed the same day
])
def test_swap_per_night_triple_wednesday(stub_rules, signal_at, end, side, nights):
    df = _market("2025-11-17", "2026-01-01")
    when = pd.Timestamp(signal_at, tz="UTC")
    stub_rules(lambda t: side if t == when else None)
    r, tf = _run(_settings(), df, end=pd.Timestamp(end, tz="UTC"))
    assert len(tf) == 1
    t = tf.iloc[0]
    per_lot = -12.60 if side == "buy" else -4.60
    assert t["swap"] == pytest.approx(per_lot * t["volume"] * nights, abs=0.011)
    price_pnl = (t["exit"] - t["entry"]) * (1 if side == "buy" else -1) * 100 * t["volume"]
    assert t["pnl"] == pytest.approx(price_pnl + t["swap"], abs=0.02)
    m = summarize(tf, r.equity, r.initial_balance)
    assert m["total_swap"] == pytest.approx(t["swap"])
    assert r.equity.iloc[-1] == pytest.approx(r.initial_balance + tf["pnl"].sum())


def test_swap_off_for_symbols_without_config(stub_rules):
    df = _market("2025-11-17", "2026-01-01")
    when = pd.Timestamp("2025-12-16 08:00", tz="UTC")
    stub_rules(lambda t: "buy" if t == when else None)
    s = _settings()
    s.backtest.swap_long_per_lot = {}
    _, tf = _run(s, df, end=pd.Timestamp("2025-12-19 12:00", tz="UTC"))
    assert tf.iloc[0]["swap"] == 0


def test_min_sl_price_and_daily_break(stub_rules):
    df = _market("2025-12-01", "2025-12-27")
    s = _settings()
    s.strategy.min_sl_price = 15.0  # the stub's stop is 10 USD
    first = df.index[310]
    stub_rules(lambda t: "buy" if t >= first else None)
    r, tf = _run(s, df)
    assert len(tf) == 0 and any(k.startswith("verify: stop distance") for k in r.rejects)

    s = _settings()
    s.risk.session = SessionCfg(daily_break_start="22:55", daily_break_end="01:15", friday_cutoff_hour=21,
                                monday_start_hour=1)
    s.risk.max_positions_per_symbol = 1
    when = pd.Timestamp("2025-12-17 22:00", tz="UTC")  # closes 23:00 server: inside the daily break
    stub_rules(lambda t: "buy" if t == when else None)
    _, tf = _run(s, df)
    assert len(tf) == 0
    when = pd.Timestamp("2025-12-17 21:00", tz="UTC")  # closes 22:00 server: allowed
    stub_rules(lambda t: "buy" if t == when else None)
    _, tf = _run(s, df)
    assert len(tf) == 1
