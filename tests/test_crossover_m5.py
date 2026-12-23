"""24 Dec 2026: the EMA 21 / SMA 50 crossover on M5 (strategy.crossover_m5) next to the other rules, and the lot limit
of trades placed by hand (risk.manual_max_lots) next to the bot's 0.01 lot."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from conftest import real_load_settings
from sqlalchemy import select
from test_control import make_control
from test_live import FakeJev, env, make_pipeline  # noqa: F401  (fixture)

from fxbot.config import CrossoverCfg, LimitViolation, check_hard_limits
from fxbot.core.pending import PendingView
from fxbot.indicators import add_indicators
from fxbot.storage.models import Signal, Trade
from fxbot.strategy import retest as rt
from fxbot.strategy.s5_rules import S5Params, s5_columns
from fxbot.timeutil import server_to_utc
from fxbot.trading.live_manager import LiveManager

M5 = CrossoverCfg(enabled=True, entry="M5", trend="H1", pair="21/50", trend_filter=False, sl_atr=3.0, tp_r=1.5,
                  max_hours=12, filters=False, one_per_day=False)


def _market(n=1500, seed=4) -> pd.DataFrame:
    c = 2000 + np.cumsum(np.random.default_rng(seed).normal(0, 2.0, n))
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) + 0.7, "low": np.minimum(o, c) - 0.7, "close": c,
                         "tick_volume": 100, "spread": 20, "real_volume": 0},
                        index=pd.date_range("2025-03-03", periods=n, freq="5min", tz="UTC"))


def _entries(df: pd.DataFrame, s) -> list[tuple[int, int, int]]:
    """(bar, side, bar of the cross) for every entry of the rule on ``df``."""
    e = s5_columns(add_indicators(df, s.strategy))
    lg, sh, src = rt.crossover_retest_masks(e, S5Params("cross", trend="none", sl_atr=3.0, tp_r=1.5, pair="21/50"),
                                            s.strategy.retest)
    return [(i, 1 if lg[i] else -1, int(src[i])) for i in np.flatnonzero(lg | sh)]


def _setup(env, limits_off=True):  # noqa: F811
    p, notifier = make_pipeline(env, "auto", FakeJev())
    real, _ = real_load_settings()
    s = p.s
    s.symbols = ["XAUUSD"]
    s.strategy.ema, s.strategy.filters, s.strategy.retest = (real.strategy.ema, real.strategy.filters,
                                                             real.strategy.retest)
    s.strategy.crossover_m5 = M5.model_copy()
    if limits_off:
        s.risk.max_trades_per_day = s.risk.max_open_positions = s.risk.max_positions_per_symbol = 99
        s.risk.max_total_open_risk_pct = s.risk.max_daily_loss_pct = 99.0
        s.risk.min_entry_spacing_atr, s.risk.same_direction_only = 0.0, False
    return p, notifier


def _at(gw, df: pd.DataFrame, i: int):
    """The market right after bar ``i`` closed: MT5 shows the next, forming bar last. Returns the UTC time."""
    now = df.iloc[: i + 2]
    gw.frames[("XAUUSD", "M5")] = now
    gw.frames[("XAUUSD", "H1")] = _market(400, 9).set_axis(
        pd.date_range(end=now.index[-1].floor("h"), periods=400, freq="1h", tz="UTC"))
    gw.frames[("XAUUSD", "M15")] = gw.frames[("XAUUSD", "H1")].set_axis(
        pd.date_range(end=now.index[-1].floor("15min"), periods=400, freq="15min", tz="UTC"))
    px = float(df["close"].iloc[i])
    gw.ticks["XAUUSD"] = (px - 0.1, px + 0.1)
    return server_to_utc(now.index[-1].to_pydatetime()) + timedelta(seconds=5)


def test_real_config_runs_the_tested_rule_and_keeps_the_loss_stops():
    s, h = real_load_settings()
    assert s.strategy.crossover_m5 == M5
    assert (s.risk.max_losses_in_row_per_day, s.risk.max_losses_per_week) == (3, 8)
    assert (s.risk.max_lots, s.risk.manual_max_lots, s.risk.manual_lot_cap) == (0.01, 0.5, 0.5)
    s.risk.manual_max_lots = 0.6  # the client's hard limit also holds for manual trades
    with pytest.raises(LimitViolation, match="manual_max_lots"):
        check_hard_limits(s, h)
    s.risk.manual_max_lots = None
    assert s.risk.manual_lot_cap == 0.01


async def test_live_entries_are_the_backtested_ones_and_one_per_cross(env):  # noqa: F811
    gw, db, _ = env
    p, _ = _setup(env)
    df = _market()
    session = [x for x in _entries(df, p.s) if 620 < x[0] < 1380 and 2 <= df.index[x[0]].hour < 21]
    same_day = [x for x in session if sum(df.index[y[2]].date() == df.index[x[2]].date() and y[1] == x[1]
                                          for y in session) > 1]
    assert len(session) >= 6 and same_day  # several crosses a day in one direction: all of them count
    for i, side, src in session:
        now = _at(gw, df, i)
        out = await p.on_bar_close_crossover("XAUUSD", now, name="crossover_m5")
        assert out.status == "opened", (i, out.reason)
        with db.session() as s:
            t = s.scalars(select(Trade).order_by(Trade.id.desc())).first()
            sig = s.get(Signal, t.signal_id)
            assert (t.strategy, sig.timeframe, sig.direction) == ("crossover_m5", "M5", "buy" if side > 0 else "sell")
            assert sig.snapshot["leg_id"] == rt.cross_bar_leg("XAUUSD", "crossover_m5", df.index[src],
                                                              "up" if side > 0 else "down")
            assert abs(sig.tp - sig.entry) == pytest.approx(1.5 * abs(sig.entry - sig.sl))
        again = await p.on_bar_close_crossover("XAUUSD", now, name="crossover_m5")
        assert "already decided" in again.reason  # never twice for one cross
    quiet = next(i for i in range(700, 900) if i not in {x[0] for x in session} and df.index[i].hour == 12)
    assert (await p.on_bar_close_crossover("XAUUSD", _at(gw, df, quiet), name="crossover_m5")).status == "no_signal"


async def test_pending_shows_the_m5_setup_until_its_retest(env):  # noqa: F811
    gw = env[0]
    p, _ = _setup(env)
    p.s.strategy.rule_set, p.s.strategy.daily_min.enabled = "pullback", False
    df = _market()
    i, side, src = next(x for x in _entries(df, p.s) if x[0] > 620 and x[0] - x[2] >= 2 and
                        2 <= df.index[x[0]].hour < 20)
    now = _at(gw, df, i - 1)
    d = await PendingView(p).build(5000.0, 5.0, 1, now)
    row = next(r for r in d["items"] if r["strategy"] == "crossover_m5")
    assert d["errors"] == [] and row["timeframe"] == "M5" and row["side"] == ("buy" if side > 0 else "sell")
    assert row["ready"]  # no EMA / MACD / RSI check on this rule
    assert row["since"] == server_to_utc(df.index[src].to_pydatetime()) + timedelta(minutes=5)


async def test_fast_management_touches_only_its_own_trades_and_never_asks_jev(env):  # noqa: F811
    gw, db, _ = env
    p, notifier = _setup(env)
    df = _market()
    now = _at(gw, df, 800)
    spec = await p.spec("XAUUSD")
    bid = gw.ticks["XAUUSD"][0]
    for strategy, hours in (("london", 13), ("crossover_m5", 13), ("crossover_m5", 1)):
        res = await p.ex.open_market("XAUUSD", "buy", 0.01, bid - 20, bid + 30, spec, strategy)
        with db.session() as s:
            s.add(Trade(ticket=res.ticket, symbol="XAUUSD", direction="buy", volume=0.01, entry_price=bid, sl=bid - 20,
                        tp=bid + 30, initial_risk=20, opened_at=now - timedelta(hours=hours), source="auto",
                        sl_history=[], strategy=strategy))
    asked = []

    async def review(*a, **k):
        asked.append(1)
        return []

    mgr = LiveManager(p.s, db, p.md, p.ex, notifier, p.spec, jev=SimpleNamespace())
    mgr._jev_review = review
    p.s.ai.jev_enabled = p.s.ai.manage.enabled = True
    actions = await mgr.manage_symbol("XAUUSD", now, strategy="crossover_m5")
    assert len(actions) == 1 and "time" in actions[0]  # 13 h old, its limit is 12 h
    assert len(gw.positions) == 2 and asked == []
    with db.session() as s:
        left = s.scalars(select(Trade.strategy).where(Trade.ticket.in_([x.ticket for x in gw.positions]))).all()
    assert sorted(left) == ["crossover_m5", "london"]
    await mgr.manage_symbol("XAUUSD", now)  # the main bar close: every trade, with Jev
    assert asked == [1]


async def test_orchestrator_runs_the_m5_rule_between_main_bars(monkeypatch):
    import fxbot.core.orchestrator as orch
    from fxbot.mt5.market_data import TIMEFRAMES, BarCloseTracker

    last = {"M15": pd.Timestamp("2026-01-06 10:00", tz="UTC"), "M5": pd.Timestamp("2026-01-06 10:10", tz="UTC")}
    calls = []

    async def call(fn, sym, tf, start, count):
        return [next(k for k, v in TIMEFRAMES.items() if v == tf)]

    monkeypatch.setattr(orch, "rates_to_frame", lambda r: pd.DataFrame(index=[last[r[0]]]))

    class Fake:
        async def manage_symbol(self, sym, strategy=None):
            calls.append(("manage", strategy))
            return []

        async def on_bar_close(self, sym):
            calls.append(("main", None))
            return SimpleNamespace(status="no_signal", reason="", signal_id=None)

        async def on_bar_close_crossover(self, sym, name="crossover"):
            calls.append(("cross", name))
            return SimpleNamespace(status="no_signal", reason="", signal_id=None)

    async def nothing(*a, **k):
        return None

    st = SimpleNamespace(crossovers={"crossover": CrossoverCfg(), "crossover_m5": M5.model_copy()}, setups={})
    o = SimpleNamespace(s=SimpleNamespace(symbols=["XAUUSD"], strategy=st, timeframes=SimpleNamespace(entry="M15")),
                        gw=SimpleNamespace(call=call), tracker=BarCloseTracker(), manager=Fake(), pipeline=Fake(),
                        bus=None, _refresh_atr=nothing, _setup_bars=nothing, _daily_min_bar=nothing)
    for name in ("_crossover_bar", "_fast_crossover_bar"):
        setattr(o, name, getattr(orch.Orchestrator, name).__get__(o))
    check = orch.Orchestrator.check_bars.__get__(o)
    await check()  # the first look only remembers the bars
    assert calls == []
    last["M5"] += pd.Timedelta(minutes=5)
    await check()
    await check()  # same bar: nothing more
    assert calls == [("manage", "crossover_m5"), ("cross", "crossover_m5")]
    calls.clear()
    last["M5"] += pd.Timedelta(minutes=5)
    last["M15"] += pd.Timedelta(minutes=15)
    await check()
    assert calls == [("manage", None), ("main", None), ("cross", "crossover_m5")]  # managed once
    calls.clear()
    st.crossovers["crossover_m5"].enabled = False  # switched off: open trades are still looked after, no new ones
    last["M5"] += pd.Timedelta(minutes=5)
    await check()
    assert calls == [("manage", "crossover_m5")]


async def test_manual_trades_are_not_held_to_the_bots_lot_size(env, tmp_path):  # noqa: F811
    ctl, p, _ = make_control(env, tmp_path)
    r = p.s.risk
    r.max_lots, r.manual_max_lots = 0.01, 0.5
    spec, px = await p.spec("EURUSD"), env[0].ticks["EURUSD"][1]
    auto = await p.ex.size("EURUSD", "buy", px, px - 0.002, spec, 100_000, 1.0)
    assert auto.lots == 0.01
    ok = await ctl.preview_manual_trade("t", "EURUSD", "buy", lots=0.3)
    assert ok.ok and ok.data["plan"]["lots"] == 0.3, ok.message
    by_risk = await ctl.preview_manual_trade("t", "EURUSD", "buy", risk_pct=1.0)
    assert by_risk.ok and by_risk.data["plan"]["lots"] == 0.5, by_risk.message
    over = await ctl.preview_manual_trade("t", "EURUSD", "buy", lots=0.6)
    assert not over.ok and "0.50 lot cap for manual trades" in over.message
