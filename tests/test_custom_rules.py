"""Custom rule sets D to H (strategy/custom_rules.py): prefilter exactness and the helper columns."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from fxbot.config import load_settings
from fxbot.indicators import add_indicators
from fxbot.strategy import custom_rules as cr
from fxbot.timeutil import server_index_to_utc


def _frame(closes, freq, start, noise=0.4):
    c = np.asarray(closes, dtype=float)
    idx = pd.date_range(start, periods=len(c), freq=freq, tz="UTC")
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) + noise, "low": np.minimum(o, c) - noise, "close": c,
                         "tick_volume": 100, "spread": 20}, index=idx)


@pytest.fixture(scope="module")
def setup():
    s, _ = load_settings()
    rng = np.random.default_rng(3)
    n = 24 * 400
    c = 1800 + np.cumsum(rng.normal(0, 3.0, n)) + 40 * np.sin(np.arange(n) / 300)
    raw = _frame(c, "1h", "2021-01-04")
    d1 = raw.resample("1D").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    e = cr.custom_columns(add_indicators(raw, s.strategy), d1)
    trend = add_indicators(_frame(np.linspace(1500, 2000, 900), "4h", "2020-09-01"), s.strategy)
    return s, e, trend


def test_columns(setup):
    _, e, _ = setup
    utc = server_index_to_utc(e.index)
    day = pd.Timestamp("2021-03-10", tz="UTC")
    today = utc.normalize() == day
    asia = today & (utc.hour < 7)
    assert np.allclose(e.loc[today & (utc.hour >= 7), "asia_hi"], e.loc[asia, "high"].max())
    assert e.loc[asia, "asia_hi"].isna().all()
    prev = utc.normalize() == pd.Timestamp("2021-03-09", tz="UTC")
    assert np.allclose(e.loc[today, "pd_hi"], e.loc[prev, "high"].max())
    ny = today & (utc.hour >= 12) & (utc.hour < 14)
    assert np.allclose(e.loc[today & (utc.hour >= 14), "ny_lo"], e.loc[ny, "low"].min())
    assert e["vol_hi"].any() and not e["vol_hi"].all()
    assert e["nr4"].any() and e["nr7"].sum() <= e["nr4"].sum()


CASES = [
    cr.CustomParams("asia", "none", "off", "range", 1.5),
    cr.CustomParams("asia", "trend", "on", "mid", 2.5),
    cr.CustomParams("ny", "none", "off", "mid", 1.5),
    cr.CustomParams("pday", "none", "on", "atr", 2.5, sl_atr=3.0),
    cr.CustomParams("nr", "trend", "off", "range", 1.5, nr=4),
    cr.CustomParams("nr", "none", "off", "mid", 2.5, nr=7),
    cr.CustomParams("fade", "none", "off", "buf", 1.0, sl_buf=0.5),
    cr.CustomParams("fade", "trend", "on", "buf", 2.0, sl_buf=1.0),
]


@pytest.mark.parametrize("p", CASES, ids=lambda p: f"{p.kind}-{p.trend}-{p.vol}-{p.sl}")
def test_prefilter_exact(setup, p):
    s, e, trend = setup
    e = e.iloc[: 24 * 320]
    up = np.ones(len(e), dtype=bool)
    mask = cr.custom_prefilter(e, up, ~up, p)
    hits = 0
    for i in np.r_[np.flatnonzero(mask), np.arange(300, len(e), 7)]:
        res = cr.custom_evaluate("XAUUSD", trend, e.iloc[: i + 1], s.strategy, "H1", params=p)
        assert (res.signal is not None) == bool(mask[i]), (i, res.reject_reason)
        if res.signal:
            hits += 1
            sg = res.signal
            sign = 1 if sg.direction == "buy" else -1
            assert (sg.entry - sg.sl) * sign > 0 and abs((sg.tp - sg.entry) * sign - p.tp_r * (sg.entry - sg.sl)
                                                         * sign) < 1e-6
            if p.trend == "trend":
                assert sg.direction == "buy"
    assert hits > 0
