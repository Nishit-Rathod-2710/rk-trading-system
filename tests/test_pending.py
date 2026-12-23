"""Pending view: armed setups agree with the entries the strategies really make, and expired or decided ones go."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import MetaTrader5 as mt5
import numpy as np
import pandas as pd
import pytest
from conftest import real_load_settings
from test_client_rules import _bars
from test_live import env, make_pipeline  # noqa: F401  (fixture)

from fxbot.config import RetestCfg, SetupCfg
from fxbot.core import pending as pn
from fxbot.core.pending import PendingView, last_entry_close
from fxbot.indicators import add_indicators
from fxbot.storage.models import Signal
from fxbot.strategy import research_rules as rr
from fxbot.strategy import retest as rt
from fxbot.strategy import setups as su
from fxbot.strategy.s5_rules import S5Params, s5_columns
from fxbot.timeutil import server_to_utc

NOW = datetime(2026, 1, 6, 10, 0, tzinfo=UTC)


def _market(n=1500, seed=8, vol=3.0) -> pd.DataFrame:
    c = 2000 + np.cumsum(np.random.default_rng(seed).normal(0, vol, n))
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) + 1, "low": np.minimum(o, c) - 1, "close": c,
                         "tick_volume": 100, "spread": 20, "real_volume": 0},
                        index=pd.date_range("2025-03-03", periods=n, freq="15min", tz="UTC"))


def test_retest_reports_only_a_setup_that_still_waits():
    p = RetestCfg(enabled=True, max_bars=8, touch_atr=0.3)

    def armed(rows):
        e, out = _bars(rows), {}
        raw = np.zeros(len(e), bool)
        raw[0] = True
        lvl = np.full(len(e), 100.0)
        rt.retest_masks(e, raw, np.zeros(len(e), bool), lvl, lvl, p, armed=out)
        return out

    breakout, away = (98, 106, 97, 105), (108, 112, 107, 110)
    assert armed([breakout]) == {"side": 1, "src": 0} == armed([breakout, away])
    assert armed([breakout, (102, 104, 99, 103)]) == {}  # entered
    assert armed([breakout, (105, 105, 95, 96)]) == {}  # failed


def _follow(n, start, masks_at, src_of):
    """Every entry was announced as waiting on the bar before it, with the same side and source bar."""
    hits = 0
    for i in range(start, n):
        lg, sh, src = src_of(i)
        if not (lg or sh):
            continue
        hits += 1
        a = masks_at(i)  # frame up to and including bar i - 1
        assert a and a["side"] == (1 if lg else -1) and a["src"] == src, i
    assert hits > 3


def test_crossover_and_london_entries_were_waiting_before():
    s, _ = real_load_settings()
    e = s5_columns(add_indicators(_market(), s.strategy))
    p = S5Params("cross", trend="none", sl_atr=3.0, tp_r=1.5, pair="9/21")
    lg, sh, src = rt.crossover_retest_masks(e, p, s.strategy.retest)

    def cross(i):
        out = {}
        rt.crossover_retest_masks(e.iloc[:i], p, s.strategy.retest, out)
        return out

    _follow(len(e), 300, cross, lambda i: (lg[i], sh[i], src[i]))
    le = rr.london_columns(add_indicators(_market(96 * 30, 5, 0.8), s.strategy))
    lp = rr.LondonParams("none", "range", 1.5, 16)
    lg2, sh2, src2 = rt.london_retest_masks(le, lp, s.strategy.retest)

    def london(i):
        out = {}
        rt.london_retest_masks(le.iloc[:i], lp, s.strategy.retest, out)
        return out

    _follow(len(le), 60, london, lambda i: (lg2[i], sh2[i], src2[i]))


@pytest.mark.parametrize("p", [su.SetupParams("smc", k=3, zone="ob", mode="any", sl="swing", tp_r=1.5),
                               su.SetupParams("tline", k=3, max_bars=8, sl="swing", tp_r=1.5)])
def test_setup_entries_were_waiting_before(p):
    s, _ = real_load_settings()
    e = add_indicators(_market(900), s.strategy)
    m = su.setup_masks(e, p)
    _follow(len(e), 60, lambda i: su.setup_masks(e.iloc[:i], p).notes.get("armed"),
            lambda i: (m.long[i], m.short[i], m.src[i]))


def test_last_entry_close_respects_hours_day_and_bars_left():
    last = pd.Timestamp("2026-01-06 16:30", tz="UTC")  # server time = UTC+2: 14:30 UTC
    assert last_entry_close(last, "M15", 3) == datetime(2026, 1, 6, 15, 30, tzinfo=UTC)
    assert last_entry_close(last, "M15", 8, "2026-01-06", (7, 15)) == datetime(2026, 1, 6, 15, 0, tzinfo=UTC)
    assert last_entry_close(last, "M15", 0) is None
    assert last_entry_close(last, "M15", 8, None, (7, 14)) is None  # the window is over
    assert last_entry_close(last, "M15", 8, "2026-01-05") is None


def _gold_pipeline(env):  # noqa: F811
    gw, db, _ = env
    p, _ = make_pipeline(env)
    p.s.symbols = ["XAUUSD"]
    p.s.strategy.crossover.enabled = p.s.strategy.retest.enabled = True
    p.s.strategy.crossover.entry, p.s.strategy.crossover.trend = "M15", "H1"
    p.s.strategy.crossover.trend_filter = False
    e = s5_columns(add_indicators(_market(), p.s.strategy))
    prm = S5Params("cross", trend="none", sl_atr=3.0, tp_r=1.5, pair=p.s.strategy.crossover.pair)
    for i in range(700, len(e)):  # a bar where a fresh cross waits
        out: dict = {}
        rt.crossover_retest_masks(e.iloc[i - 48:i], prm, p.s.strategy.retest, out)
        if out and out["src"] >= 45:
            break
    df = _market().iloc[: i + 1]  # the last row is the forming bar
    gw.frames[("XAUUSD", "M15")] = df
    gw.frames[("XAUUSD", "H1")] = _market(700).set_axis(
        pd.date_range(end=df.index[-1], periods=700, freq="1h", tz="UTC"))
    gw.ticks["XAUUSD"] = (2000.0, 2000.2)
    return p, server_to_utc(df.index[-1].to_pydatetime()) + timedelta(minutes=1)


async def test_waiting_row_matches_the_setup_and_goes_once_decided(env):  # noqa: F811
    p, now = _gold_pipeline(env)
    v = PendingView(p)
    d = await v.build(5000.0, 5.0, 1, now)
    assert d["errors"] == []
    row = next(i for i in d["items"] if i["strategy"] == "crossover")
    sign = 1 if row["side"] == "buy" else -1
    assert row["kind"] == "waiting" and (row["level"] - row["sl"]) * sign > 0
    assert (row["tp"] - row["level"]) * sign == pytest.approx(
        p.s.strategy.crossover.tp_r * abs(row["level"] - row["sl"]), abs=1e-3)
    assert row["since"] <= now < row["expires_at"] <= now + timedelta(hours=2) and row["lots"] > 0
    assert len(env[0].sent) == 0 and p.approvals == {}  # looking never trades
    df = env[0].frames[("XAUUSD", "M15")]
    e = s5_columns(add_indicators(df.iloc[:-1], p.s.strategy))
    src = pd.Timestamp(row["since"]) - pd.Timedelta(minutes=15)
    day = next(str(x) for t, x in zip(e.index, e["utc_day"], strict=True) if server_to_utc(t.to_pydatetime()) == src)
    leg = rt.crossover_leg("XAUUSD", day, "up" if sign > 0 else "down")
    with env[1].session() as s:
        s.add(Signal(symbol="XAUUSD", timeframe="M15", direction=row["side"], entry=1, sl=1, tp=1, rule_score=1,
                     snapshot={"leg_id": leg}, outcome="skipped"))
    assert not [i for i in (await v.build(5000.0, 5.0, 1, now))["items"] if i["strategy"] == "crossover"]


async def test_daily_minimum_broker_orders_and_blocks(env):  # noqa: F811
    gw, _, state = env
    p, _ = make_pipeline(env)
    p.s.strategy.daily_min.enabled = True
    gw.orders = (SimpleNamespace(ticket=9, symbol="EURUSD", type=mt5.ORDER_TYPE_BUY_LIMIT, price_open=1.1, sl=1.09,
                                 tp=0.0, volume_current=0.01, time_setup=int(NOW.timestamp()), time_expiration=0),
                 SimpleNamespace(ticket=10, symbol="GBPUSD", type=mt5.ORDER_TYPE_BUY_LIMIT))
    v = PendingView(p)
    d = await v.build(5000.0, 5.0, 0, NOW)
    broker, daily = d["items"]
    assert (broker["ticket"], broker["side"], broker["tp"], broker["name"]) == (9, "buy", None, "MT5 buy limit")
    assert daily["kind"] == "scheduled" and daily["since"].hour == p.s.strategy.daily_min.after_utc_hour
    assert d["blocked"] is None
    assert [i["kind"] for i in (await v.build(5000.0, 5.0, 1, NOW))["items"]] == ["broker"]  # a trade opened today
    state.pause("test", actor="pytest")
    assert (await v.build(5000.0, 5.0, 1, NOW))["blocked"] == "paused"


async def test_a_failing_part_does_not_hide_the_rest(env, monkeypatch):  # noqa: F811
    p, _ = make_pipeline(env)
    p.s.strategy.daily_min.enabled = True
    p.s.strategy.setups = {"smc": SetupCfg(enabled=True)}

    def boom(*a, **k):
        raise RuntimeError("no bars")

    monkeypatch.setattr(pn, "setup_masks", boom)
    d = await PendingView(p).build(5000.0, 5.0, 0, NOW)
    assert d["errors"] == ["smc"] and [i["kind"] for i in d["items"]] == ["scheduled"]
