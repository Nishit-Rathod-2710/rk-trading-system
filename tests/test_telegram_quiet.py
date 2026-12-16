"""Telegram stays quiet about MT5 / system errors and the daily-minimum note, and sends no daily report on weekends;
the dashboard and the log keep every message (Nishit, 16 Dec 2026)."""

from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from test_daily_min import DAY, pipe
from test_dashboard_api import make_orch
from test_live import env as env  # noqa: F401  (fixture)

from fxbot.config import Secrets, load_settings
from fxbot.core.events import Event
from fxbot.core.notifier import NOT_FOR_TELEGRAM, no_telegram, should_announce, should_announce_on_telegram
from fxbot.telegram.bot import TelegramNotifier, is_trading_day


def _bot() -> TelegramNotifier:
    s, _ = load_settings()
    bot = TelegramNotifier(s.model_copy(deep=True), Secrets(telegram_bot_token="123456:TEST",
                                                            telegram_allowed_chat_ids="111"))
    bot.send = AsyncMock()
    return bot


def test_marker_keeps_a_message_off_telegram_only():
    quiet = Event("error", "Error in snapshot loop (x1): MT5 initialize failed: (-6, 'Terminal: Authorization "
                           "failed')", "error", no_telegram({"loop": "snapshot"}))
    assert quiet.data == {"loop": "snapshot", NOT_FOR_TELEGRAM: True}
    assert should_announce(quiet)  # other channels (plain notifiers) still get it
    assert not should_announce_on_telegram(quiet)
    assert should_announce_on_telegram(Event("error", "Order FAILED XAUUSD buy: no money", "error"))


async def test_telegram_skips_system_errors_but_sends_trade_problems_and_alerts():
    bot = _bot()
    for ev in (
        Event("error", "Error in snapshot loop (x1): MT5 initialize failed", "error", no_telegram()),
        Event("critical", "SYSTEM PROBLEM: MT5 disconnected. New entries paused", "critical", no_telegram()),
        Event("info", "System healthy again: new entries resumed.", "info", no_telegram()),
        Event("error", "Dashboard web server stopped: port busy", "error", no_telegram()),
        Event("warning", "News startup problem: 429", "warning", no_telegram()),
        Event("info", "No trade opened today (2026-12-07). The daily minimum trade was skipped: no reason recorded",
              "warning", no_telegram({"daily_min": "skipped"})),
    ):
        await bot.on_event(ev)
    bot.send.assert_not_called()
    for ev in (
        Event("error", "Order FAILED XAUUSD buy: no money", "error"),
        Event("error", "Could not close XAUUSD #1 (time): market closed", "error"),
        Event("jump", "JUMP ALERT XAUUSD: moved +30 (3.1x ATR) in 40s. Action: tighten.", "critical"),
        Event("trade_opened", "OPENED XAUUSD BUY 0.10 lots", "info"),
    ):
        await bot.on_event(ev)
    assert [c.args[0] for c in bot.send.call_args_list] == [
        "Order FAILED XAUUSD buy: no money", "Could not close XAUUSD #1 (time): market closed",
        "JUMP ALERT XAUUSD: moved +30 (3.1x ATR) in 40s. Action: tighten.", "OPENED XAUUSD BUY 0.10 lots"]


def test_loop_error_reaches_the_bus_marked_for_dashboard_only(env, tmp_path, monkeypatch):  # noqa: F811
    o = make_orch(env, tmp_path, monkeypatch)

    async def failing():
        o.stop()
        raise RuntimeError("MT5 initialize failed: (-6, 'Terminal: Authorization failed')")

    async def go():
        await o._every(0.01, failing, "snapshot")
        await o.news.aclose()

    asyncio.run(go())
    ev = next(e for e in o.bus.history() if e.text.startswith("Error in snapshot loop"))
    assert ev.level == "error" and ev.data[NOT_FOR_TELEGRAM] is True  # still on the bus: dashboard and log see it
    assert not should_announce_on_telegram(ev)


async def test_daily_min_note_is_kept_off_telegram(env):  # noqa: F811
    p, notifier = pipe(env)
    env[2].pause("weekly loss limit: 5 losing trades this week", actor="risk")
    await p.on_bar_close_daily_min("EURUSD", DAY)
    await p.on_bar_close_daily_min("EURUSD", DAY.replace(hour=20, minute=0))
    notes = [(t, d) for _, t, d in notifier.events if t.startswith("No trade opened today")]
    assert len(notes) == 1 and notes[0][1][NOT_FOR_TELEGRAM] is True


def test_no_daily_report_on_saturday_or_sunday():
    ist = ZoneInfo("Asia/Kolkata")
    days = {d: is_trading_day(datetime(2026, 12, d, 22, 0, tzinfo=ist)) for d in range(14, 21)}  # Mon 14 to Sun 20
    assert days == {14: True, 15: True, 16: True, 17: True, 18: True, 19: False, 20: False}
