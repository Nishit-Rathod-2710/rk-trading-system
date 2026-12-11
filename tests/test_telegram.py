from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_rules import setup_frames

from fxbot.config import Secrets, load_settings
from fxbot.storage.db import Database
from fxbot.storage.models import AuditLog, Signal, Trade
from fxbot.telegram.logic import (
    apply_setting,
    load_overrides,
    manual_levels,
    period_start,
    pnl_text,
    prepare_setting,
    signals_text,
)


def fresh():
    s, h = load_settings()
    return s.model_copy(deep=True), h


def test_prepare_setting_valid_and_rejections():
    s, h = fresh()
    c = prepare_setting(s, h, "risk.risk_per_trade_pct", "0.5")
    assert (c.old, c.new) == (1.0, 0.5)
    assert s.risk.risk_per_trade_pct == 1.0  # not applied yet
    with pytest.raises(ValueError, match="hard limits"):
        prepare_setting(s, h, "risk.risk_per_trade_pct", "12")  # ceiling 10
    with pytest.raises(ValueError, match="cannot be changed"):
        prepare_setting(s, h, "allow_live", "true")
    with pytest.raises(ValueError, match="needs a float"):
        prepare_setting(s, h, "risk.risk_per_trade_pct", "abc")
    with pytest.raises(ValueError):
        prepare_setting(s, h, "strategy.min_rule_score", "1.5")  # field range 0..1


def test_apply_and_reload_overrides(tmp_path):
    s, h = fresh()
    path = tmp_path / "ov.json"
    apply_setting(s, prepare_setting(s, h, "risk.max_trades_per_day", "3"), path)
    assert s.risk.max_trades_per_day == 3
    s2, _ = fresh()
    assert load_overrides(s2, h, path) == ["risk.max_trades_per_day=3"]
    assert s2.risk.max_trades_per_day == 3
    # A saved value that later violates the hard limits is skipped, not applied.
    path.write_text('{"risk.risk_per_trade_pct": 12}', encoding="utf-8")
    s3, _ = fresh()
    assert load_overrides(s3, h, path) == [] and s3.risk.risk_per_trade_pct == 1.0


def test_period_start_server_days():
    now = datetime(2026, 11, 11, 10, 0, tzinfo=UTC)  # Wednesday; server = UTC+2
    assert period_start("today", now) == datetime(2026, 11, 10, 22, 0, tzinfo=UTC)
    assert period_start("week", now) == datetime(2026, 11, 8, 22, 0, tzinfo=UTC)  # Monday 00:00 server


def test_pnl_and_signals_text(tmp_path):
    db = Database(tmp_path / "t.db")
    now = datetime(2026, 11, 11, 10, 0, tzinfo=UTC)
    assert "no closed trades" in pnl_text(db, "today", now)
    with db.session() as s:
        for profit, r in ((500.0, 1.0), (-250.0, -0.5)):
            s.add(Trade(ticket=1, symbol="EURUSD", direction="buy", volume=1, entry_price=1.1, sl=1.09, tp=1.12,
                        initial_risk=500, opened_at=now - timedelta(hours=3), closed_at=now - timedelta(hours=1),
                        profit=profit, r_multiple=r))
        s.add(Signal(symbol="EURUSD", timeframe="M15", direction="buy", entry=1.1, sl=1.09, tp=1.12, rule_score=0.8,
                     outcome="skipped", outcome_reason="news blackout: USD CPI <in 10 min>"))
    txt = pnl_text(db, "today", now)
    assert "+250.00 from 2 trades" in txt and "win rate 50%" in txt and "+0.25R" in txt
    assert "&lt;in 10 min&gt;" in signals_text(db)  # escaped for Telegram HTML


@pytest.mark.parametrize("direction", ["buy", "sell"])
def test_manual_levels(direction):
    s, _ = fresh()
    _, entry = setup_frames(1)
    price = float(entry["close"].iloc[-1])
    plan = manual_levels(entry[["open", "high", "low", "close", "tick_volume", "spread", "real_volume"]],
                         direction, price, s)
    sign = 1 if direction == "buy" else -1
    assert (price - plan.sl) * sign >= 1.5 * plan.atr - 1e-12
    assert (plan.tp - price) * sign == pytest.approx(2 * abs(price - plan.sl))


async def test_guard_ignores_unknown_chats(tmp_path):
    from fxbot.telegram.bot import TelegramNotifier

    s, _ = fresh()
    sec = Secrets(telegram_bot_token="123456:TEST", telegram_allowed_chat_ids="111")
    bot = TelegramNotifier(s, sec)
    db = Database(tmp_path / "t.db")
    bot.attach(SimpleNamespace(db=db))
    handler = AsyncMock()
    msg = SimpleNamespace(text="/stopall", reply_text=AsyncMock())
    await bot._guard("stopall", handler)(SimpleNamespace(effective_chat=SimpleNamespace(id=999),
                                                         effective_message=msg), None)
    handler.assert_not_called()
    msg.reply_text.assert_not_called()  # no response at all to strangers
    await bot._guard("status", handler)(SimpleNamespace(effective_chat=SimpleNamespace(id=111),
                                                        effective_message=msg), None)
    handler.assert_called_once()
    with db.session() as sess:
        rows = sess.query(AuditLog).all()
        assert [r.detail["allowed"] for r in rows] == [False, True]
