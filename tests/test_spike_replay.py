"""B2: replay a real gold news spike through the jump detector and the fail-safe action.

Fixture: tests/fixtures/xauusd_cpi_2026-11-10.csv.gz, written by scripts/fetch_spike_ticks.py from MetaQuotes-Demo
ticks around the US CPI release (10 Nov 2026, 13:30 UTC), bid sampled every 2 s like ``check_jumps``, plus the
M15 ATR(14) the bot would have used. Gold fell about 26 USD (3.8 ATR) within seconds of the release.
"""

from __future__ import annotations

import asyncio
import gzip
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_live import env as env  # noqa: F401  (fixture)

from fxbot.config import load_settings
from fxbot.mt5.market_data import SymbolSpec
from fxbot.trading.failsafe import JumpDetector

FIXTURE = Path(__file__).parent / "fixtures" / "xauusd_cpi_2026-11-10.csv.gz"


def load_spike():
    with gzip.open(FIXTURE, "rt", encoding="utf-8") as f:
        meta = json.loads(f.readline()[2:])
        assert f.readline().strip() == "utc,bid"
        rows = [(datetime.fromisoformat(t).replace(tzinfo=UTC), float(b)) for t, b in
                (line.strip().split(",") for line in f if line.strip())]
    return meta, rows


def replay(rows, atr, quiet=False):
    s, _ = load_settings()
    d = JumpDetector(s.failsafe.jump.atr_mult, s.failsafe.jump.window_seconds)
    return [ev for t, bid in rows if (ev := d.feed("XAUUSD", t, bid, atr, quiet=quiet))]


def test_cpi_spike_fires_once_right_after_the_release():
    meta, rows = load_spike()
    release = datetime.fromisoformat(meta["event_utc"])
    assert len(rows) > 1500 and meta["atr_m15"] > 0
    events = replay(rows, meta["atr_m15"])
    assert len(events) == 1  # the calm half hour before and the choppy half hour after raise nothing
    ev = events[0]
    assert release <= ev.at <= release + timedelta(seconds=30)  # caught within 30 s
    assert ev.move < 0 and ev.atr_multiple >= 3.0  # the real move: gold fell on the CPI print


def test_no_alert_before_the_release_or_when_quiet():
    meta, rows = load_spike()
    release = datetime.fromisoformat(meta["event_utc"])
    assert replay([r for r in rows if r[0] < release], meta["atr_m15"]) == []
    # The same move inside the daily break window (quiet) is ignored, as for gold reopen artefacts.
    assert replay(rows, meta["atr_m15"], quiet=True) == []


def test_a_much_higher_threshold_would_have_missed_it():
    """Guards the 3.0 setting: the real CPI spike is 3.8 ATR, so a much higher threshold would miss it."""
    meta, rows = load_spike()
    d = JumpDetector(6.0, 60)
    assert not [e for t, bid in rows if (e := d.feed("XAUUSD", t, bid, meta["atr_m15"]))]


async def test_jump_action_tightens_on_the_replayed_spike(env, tmp_path, monkeypatch):  # noqa: F811
    """on_jump=tighten with the real event: alert, XAUUSD paused 60 min, profitable positions to breakeven, the
    losing one left alone. No position is closed."""
    import fxbot.core.orchestrator as orch_mod
    from fxbot.config import Secrets
    from fxbot.core.notifier import ConsoleNotifier

    meta, rows = load_spike()
    ev = replay(rows, meta["atr_m15"])[0]
    pre = next(b for t, b in rows if t >= ev.at - timedelta(seconds=60))  # price before the drop
    post = next(b for t, b in rows if t >= ev.at)

    gw = env[0]
    monkeypatch.setattr(orch_mod, "MT5Gateway", lambda secrets: gw)
    monkeypatch.setattr(orch_mod, "with_alias", lambda g, alias: g)
    monkeypatch.setattr(orch_mod, "KILL_FLAG", tmp_path / "kill.flag")
    s, _ = load_settings()
    s = s.model_copy(deep=True)
    s.symbols = ["XAUUSD"]
    s.storage.db_path = str(tmp_path / "orch.db")
    s.failsafe.on_jump = "tighten"
    legacy = ConsoleNotifier()
    o = orch_mod.Orchestrator(s, Secrets(_env_file=None, openrouter_api_key=None), legacy)

    spec = SymbolSpec.from_info(gw.symbols["XAUUSD"])
    gw.ticks["XAUUSD"] = (pre, round(pre + 0.13, 2))
    for side, sl, tp in (("sell", pre + 15, pre - 30), ("sell", pre + 15, pre - 30), ("buy", pre - 60, pre + 30)):
        assert (await o.control.ex.open_market("XAUUSD", side, 0.1, round(sl, 2), round(tp, 2), spec, "t")).ok
    before = {p.ticket: (p.type, p.price_open, p.sl) for p in gw.positions}
    gw.ticks["XAUUSD"] = (post, round(post + 0.13, 2))  # after the drop: sells in profit, the buy losing

    tasks = [asyncio.create_task(orch_mod.run_subscriber(sub, fn)) for sub, fn in o._subs]
    await o.on_jump(ev)
    await o._stop_subscribers(tasks)

    assert any("JUMP ALERT XAUUSD" in m and "Action: tighten" in m for _, m in legacy.messages)
    assert o.state.symbol_paused("XAUUSD", ev.at + timedelta(minutes=59))
    assert not o.state.symbol_paused("XAUUSD", ev.at + timedelta(minutes=61))
    after = {p.ticket: p.sl for p in gw.positions}
    assert set(after) == set(before)  # nothing closed
    for ticket, (ptype, price_open, sl) in before.items():
        if ptype == 1:  # sell, in profit: SL moved to the entry price
            assert after[ticket] == pytest.approx(price_open)
        else:  # buy, losing: untouched
            assert after[ticket] == pytest.approx(sl)
    await o.news.aclose()
