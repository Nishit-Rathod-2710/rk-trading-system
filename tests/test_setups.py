"""Multi-strategy price-action setups (strategy/setups.py, 16 Dec 2026): the masks never look ahead, the
backtest prefilter equals the bar-by-bar evaluator, the config is validated, and a live setup signal opens a trade
labelled with the setup's name, with its own risk and time limit."""

from __future__ import annotations

from datetime import timedelta

import numpy as np
import pandas as pd
import pytest
from test_live import NOW, FakeJev, env, make_pipeline, settings  # noqa: F401

from fxbot.config import SetupCfg, StrategyCfg, load_settings
from fxbot.indicators import add_indicators
from fxbot.mt5.market_data import MarketData
from fxbot.storage.models import Trade
from fxbot.strategy import setups as su
from fxbot.strategy.signal import CandidateSignal, RuleResult
from fxbot.trading.live_manager import LiveManager

PARAMS = [su.SetupParams("smc"), su.SetupParams("smc", k=5, zone="ob", mode="any", sl="swing", tp_r=3.0),
          su.SetupParams("zone", k=3, lookback=80), su.SetupParams("zone", k=6, touches=3, tol_atr=0.4),
          su.SetupParams("tline", k=3, sl="retest"), su.SetupParams("tline", k=5, max_bars=8, sl="swing"),
          su.SetupParams("emafib", k=3), su.SetupParams("emafib", k=5, ema="slow", min_leg_atr=4.0),
          su.SetupParams("smc", hours=(7, 17))]


def _market(n: int = 2500, seed: int = 7) -> pd.DataFrame:
    """Trending, swinging gold-like M15 bars (server time index)."""
    rng = np.random.default_rng(seed)
    t = np.arange(n)
    drift = 30 * np.sin(t / 400) + 8 * np.sin(t / 37)
    close = 2000 + np.cumsum(rng.normal(0, 1.2, n)) + drift
    open_ = np.r_[close[0], close[:-1]] + rng.normal(0, 0.3, n)
    high = np.maximum(open_, close) + rng.gamma(2, 0.6, n)
    low = np.minimum(open_, close) - rng.gamma(2, 0.6, n)
    idx = pd.date_range("2026-01-05 01:00", periods=n, freq="15min", tz="UTC")
    df = pd.DataFrame({"open": open_, "high": high, "low": low, "close": close, "tick_volume": 100,
                       "spread": 20}, index=idx)
    s, _ = load_settings()
    return add_indicators(df, s.strategy)


@pytest.fixture(scope="module")
def market():
    return _market()


@pytest.mark.parametrize("p", PARAMS, ids=lambda p: p.label())
def test_masks_do_not_look_ahead_and_match_the_window(market, p):
    full = su.setup_masks(market, p)
    assert (full.long | full.short).sum() > 0, "the synthetic market should give this setup some entries"
    sl = full.sl[full.long]
    assert (sl < market["close"].to_numpy()[full.long]).all()
    assert (full.sl[full.short] > market["close"].to_numpy()[full.short]).all()
    cut = 1800  # bars after the cut cannot change anything before it
    part = su.setup_masks(market.iloc[:cut], p)
    assert (part.long == full.long[:cut]).all() and (part.short == full.short[:cut]).all()
    for i in range(su.WINDOW + 50, len(market), 7):  # the evaluator's window gives the same answer
        w = su.setup_masks(market.iloc[i - su.WINDOW + 1:i + 1], p)
        assert (bool(w.long[-1]), bool(w.short[-1])) == (bool(full.long[i]), bool(full.short[i])), i
        if w.long[-1] or w.short[-1]:
            assert w.sl[-1] == pytest.approx(full.sl[i])


@pytest.mark.parametrize("p", PARAMS[:8:2], ids=lambda p: p.kind)
def test_prefilter_equals_the_evaluator(market, p):
    s, _ = load_settings()
    trend = market.resample("1h").agg({"open": "first", "high": "max", "low": "min", "close": "last",
                                       "tick_volume": "sum", "spread": "max"}).dropna()
    trend = add_indicators(trend, s.strategy)
    up = np.ones(len(market), bool)
    pre = su.setup_prefilter(market, up, ~up, p)
    start = su.WINDOW + 200
    bars = sorted(set(range(start, len(market), 4)) | {int(i) for i in np.flatnonzero(pre) if i >= start})
    hits = 0
    for i in bars:
        res = su.setup_evaluate("XAUUSD", trend, market.iloc[: i + 1], s.strategy, "M15", p)
        if su.uses_trend(p):
            continue  # the trend check happens on the trend frame, the prefilter takes it from up / down
        assert (res.signal is not None) == bool(pre[i]), i
        if res.signal is not None:
            hits += 1
            sig = res.signal
            assert sig.context["strategy"] == p.kind and sig.context["leg_id"].startswith(f"XAUUSD:{p.kind}:")
            assert sig.reward_risk == pytest.approx(p.tp_r)
    assert hits > 0 or su.uses_trend(p)


def test_config_validation():
    assert su.setup_params("zone", SetupCfg(params={"touches": 3, "hours": [7, 17]})) == \
        su.SetupParams("zone", touches=3, hours=(7, 17))
    for bad in ({"kk": 1}, {"kind": "zone"}, {"zone": "x"}, {"hours": [17, 7]}):
        with pytest.raises(ValueError):
            su.setup_params("smc", SetupCfg(params=bad))
    with pytest.raises(ValueError):
        StrategyCfg(setups={"head_shoulders": SetupCfg()})
    s, _ = load_settings()  # the real settings.yaml loads with its setups block
    assert set(s.strategy.setups) <= set(su.KINDS)


def test_real_config_runs_the_two_setups_that_passed():
    from conftest import real_load_settings

    s, _ = real_load_settings()
    on = {k: c for k, c in s.strategy.setups.items() if c.enabled}
    assert set(on) == {"smc", "tline"}
    assert su.setup_params("smc", on["smc"]) == su.SetupParams("smc", k=3, zone="ob", mode="any", sl="swing",
                                                               tp_r=1.5, hours=(7, 17))
    assert on["smc"].filters and (on["smc"].entry, on["smc"].trend) == ("M15", "H1")
    assert su.setup_params("tline", on["tline"]) == su.SetupParams("tline", k=3, max_bars=8, sl="swing", tp_r=1.5,
                                                                   trend="trend")
    assert (on["tline"].entry, on["tline"].trend, on["tline"].max_hours) == ("H1", "H4", 48)
    assert s.strategy.crossover.enabled  # Nishit, 16 Dec 2026: the crossover keeps running


def test_every_target_is_one_and_a_half_r_and_passes_verification():
    """16 Dec 2026, Nishit: all targets 1.5R. A target of exactly the 1.5 minimum must not fail on rounding."""
    from conftest import real_load_settings
    from test_live import symbol_ns

    from fxbot.mt5.market_data import SymbolSpec
    from fxbot.risk.verification import verify

    s, _ = real_load_settings()
    st = s.strategy
    targets = [st.london.tp_r, st.crossover.tp_r, st.daily_min.tp_r, s.trade_management.add_ons.tp_r,
               *(su.setup_params(k, c).tp_r for k, c in st.setups.items())]
    assert targets == [1.5] * len(targets) and s.risk.min_reward_risk == 1.5
    spec = SymbolSpec.from_info(symbol_ns("XAUUSD", 2, 0.01, 100, "XAU", "USD", tick_value=1.0))
    bad = 0
    for entry, risk in ((3788.49, 29.6628581695634), (3783.71, 10.376339963108), (4321.07, 13.37)):
        sig = CandidateSignal("XAUUSD", "M15", "buy", pd.Timestamp("2026-12-16", tz="UTC"), entry, entry - risk,
                              entry + 1.5 * risk, 10.0, 1.0, [], {}, {"opposing_sr": None})
        v = verify(sig, spec, s.risk, 20, None)
        bad += any("reward:risk" in f for f in v.failures)
    assert bad == 0


async def test_live_setup_opens_a_labelled_trade_with_its_own_risk(env, monkeypatch):  # noqa: F811
    import fxbot.core.pipeline as pl

    gw, db, state = env
    p, notifier = make_pipeline(env, "auto", FakeJev())
    assert (await p.on_bar_close_setup("EURUSD", "smc", NOW)).reason == "smc: off"
    p.s.strategy.setups = {"smc": SetupCfg(enabled=True, entry="M15", trend="H1", risk_pct=0.5,
                                           params={"k": 5, "sl": "swing"})}
    seen = {}

    def fake_eval(symbol, trend, entry, cfg, tf, params):
        seen["params"], seen["tf"] = params, tf
        px, atr = float(entry["close"].iloc[-1]), float(entry["atr"].iloc[-1])
        sig = CandidateSignal(symbol, tf, "buy", entry.index[-1], px, px - 3 * atr, px + 6 * atr, atr, 1.0,
                              ["placeholder"], {"direction": "buy"},
                              {"leg_id": "EURUSD:smc:202601061200::up", "strategy": "smc", "opposing_sr": None})
        return RuleResult(sig)

    monkeypatch.setattr(pl, "setup_evaluate", fake_eval)
    factors = []
    real_size = p.ex.size

    async def spy_size(*args, **kw):
        factors.append(args[6])
        return await real_size(*args, **kw)

    monkeypatch.setattr(p.ex, "size", spy_size)
    out = await p.on_bar_close_setup("EURUSD", "smc", NOW)
    assert out.status == "opened", out.reason
    assert seen["tf"] == "M15" and seen["params"] == su.SetupParams("smc", k=5, sl="swing")
    with db.session() as s:
        assert s.query(Trade).one().strategy == "smc"
    assert gw.sent[-1]["comment"] == "fxbot smc"
    assert any("Smart money" in m for _, m in notifier.messages)
    # its own 0.5% base risk: the size factor is 0.5% / the main risk per trade (FakeJev takes it at full size)
    assert factors == [pytest.approx(0.5 / p.s.risk.risk_per_trade_pct)]
    assert "already decided" in (await p.on_bar_close_setup("EURUSD", "smc", NOW)).reason


async def test_setup_trades_get_their_own_time_limit(env):  # noqa: F811
    gw, db, state = env
    p, notifier = make_pipeline(env, "auto", FakeJev())
    await p.on_bar_close("EURUSD", NOW)
    tickets = [pos.ticket for pos in gw.positions]
    with db.session() as s:
        t = s.query(Trade).one()
        t.opened_at = NOW - timedelta(hours=13)
        t.strategy = "zone"
    s_ = settings()
    s_.trade_management.max_trade_duration_hours = 12
    s_.trade_management.exit_on_supertrend_flip = False
    s_.strategy.setups = {"zone": SetupCfg(entry="M15", max_hours=24)}
    mgr = LiveManager(s_, db, MarketData(gw), p.ex, notifier, p.spec)
    actions = await mgr.manage_symbol("EURUSD", NOW)
    assert not any("time" in a for a in actions) and [x.ticket for x in gw.positions] == tickets  # 13 h < 24 h
    s_.strategy.setups = {"zone": SetupCfg(entry="M15")}  # no own limit: the main 12 h applies
    actions = await mgr.manage_symbol("EURUSD", NOW)
    assert any(a.endswith("time ok=True") for a in actions)


def test_orchestrator_runs_each_setup_once_per_entry_bar(env, tmp_path, monkeypatch):  # noqa: F811
    import asyncio

    from test_dashboard_api import make_orch

    from fxbot.core.pipeline import Outcome

    o = make_orch(env, tmp_path, monkeypatch)
    o.s.strategy.setups = {"smc": SetupCfg(enabled=True, entry="M15"), "zone": SetupCfg(enabled=False)}
    calls = []

    async def fake(sym, kind, now_utc=None):
        calls.append((sym, kind))
        return Outcome(sym, "no_signal", f"{kind}: no setup on this bar")

    monkeypatch.setattr(o.pipeline, "on_bar_close_setup", fake)

    gw = env[0]

    async def go():
        await o._setup_bars("EURUSD")  # first look at the bars: remembered, nothing run (stale at startup)
        m15 = gw.frames[("EURUSD", "M15")]
        new = m15.iloc[[-1]].set_axis(m15.index[[-1]] + pd.Timedelta(minutes=15))
        gw.frames[("EURUSD", "M15")] = pd.concat([m15, new])
        await o._setup_bars("EURUSD")  # a new M15 bar closed: smc runs (zone is off)
        await o._setup_bars("EURUSD")  # same closed bar: not again
        await o.news.aclose()

    asyncio.run(go())
    assert calls == [("EURUSD", "smc")]
