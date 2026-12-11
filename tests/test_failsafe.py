from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import MetaTrader5 as mt5

from fxbot.dashboard.status_writer import PanelBridge, build_status
from fxbot.trading.failsafe import JumpDetector, assess_health

T0 = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)


def test_jump_detector_triggers_and_cools_down():
    d = JumpDetector(atr_mult=3.0, window_seconds=60)
    atr = 0.0010
    assert d.feed("EURUSD", T0, 1.1000, atr) is None
    assert d.feed("EURUSD", T0 + timedelta(seconds=20), 1.1015, atr) is None  # 1.5 ATR
    ev = d.feed("EURUSD", T0 + timedelta(seconds=40), 1.1032, atr)  # 3.2 ATR in 40 s
    assert ev is not None and ev.move > 0 and ev.atr_multiple > 3 and ev.seconds == 40
    # Another big move inside the cooldown is not reported again.
    assert d.feed("EURUSD", T0 + timedelta(seconds=50), 1.1070, atr) is None


def test_jump_detector_window_and_down_moves():
    d = JumpDetector(atr_mult=3.0, window_seconds=60)
    d.feed("USDJPY", T0, 150.00, 0.10)
    # Slow drift over 2 minutes is not a jump.
    assert d.feed("USDJPY", T0 + timedelta(seconds=120), 150.40, 0.10) is None
    ev = d.feed("USDJPY", T0 + timedelta(seconds=130), 150.05, 0.10)  # -0.35 = 3.5 ATR in 10 s
    assert ev is not None and ev.move < 0
    assert JumpDetector(3, 60).feed("X", T0, 1.0, 0.0) is None  # no ATR yet


def test_health_assessment():
    assert assess_health(True, {"EURUSD": 5}, True).ok
    assert not assess_health(False, {}, True).ok
    stale = assess_health(True, {"EURUSD": 900, "GBPUSD": 950}, True)
    assert not stale.ok and "no price updates" in stale.problems[0]
    assert assess_health(True, {"EURUSD": 900, "GBPUSD": 950}, False).ok  # weekend: stale ticks are normal
    assert assess_health(True, {"EURUSD": 900, "GBPUSD": 5}, True).ok  # one quiet symbol is fine


def test_status_file_and_stop_flag(tmp_path):
    pos = SimpleNamespace(ticket=7, symbol="EURUSD", type=mt5.POSITION_TYPE_BUY, volume=0.5, price_open=1.1,
                          sl=1.09, tp=1.12, profit=12.345)
    text = build_status({"mode": "semi_auto", "note": "a|b\nc"}, [pos], [("EURUSD", "10 Nov 12:00", "skipped",
                                                                          "news | blackout")])
    lines = text.strip().split("\n")
    assert lines[0] == "KV|mode|semi_auto" and lines[1] == "KV|note|a/b c"
    assert lines[2] == "POS|7|EURUSD|BUY|0.5|1.1|1.09|1.12|12.35"
    assert lines[3] == "SIG|EURUSD|10 Nov 12:00|skipped|news / blackout"
    bridge = PanelBridge(tmp_path)
    bridge.write({"mode": "auto"}, [], [])
    assert bridge.status.read_text(encoding="utf-8").startswith("KV|updated_utc|")
    assert bridge.take_stop_request() is None
    bridge.stop_flag.write_text("STOP ALL from MT5 panel at X", encoding="utf-8")
    assert bridge.take_stop_request().startswith("STOP ALL") and not bridge.stop_flag.exists()
