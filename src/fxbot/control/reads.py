"""Read helpers shared by Telegram texts and (Phase G4) the dashboard: P/L, signals, news, heartbeat.

They return plain data; each channel formats it (Telegram HTML in ``telegram/logic.py``, JSON on the web).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from fxbot.storage.db import Database
from fxbot.storage.models import AiVerdict, Signal, StateKV, Trade
from fxbot.timeutil import server_to_utc, utc_to_server

PERIODS = ("today", "week", "month", "all")


def period_start(period: str, now_utc: datetime) -> datetime:
    """Start of the period in UTC, counted in broker server days (the broker's trading day)."""
    server_day = utc_to_server(now_utc).replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "week":
        server_day -= timedelta(days=server_day.weekday())
    elif period == "month":
        server_day = server_day.replace(day=1)
    elif period == "all":
        return datetime(2000, 1, 1, tzinfo=UTC)
    return server_to_utc(server_day)


def ai_cost_since(db: Database, start: datetime) -> float:
    with db.session() as s:
        return float(s.scalar(select(func.coalesce(func.sum(AiVerdict.cost_usd), 0.0))
                              .where(AiVerdict.created_at >= start)) or 0.0)


def pnl_stats(db: Database, period: str, now_utc: datetime | None = None) -> dict:
    """Closed trades of the period. ``pnl`` is net (``Trade.profit``); ``swap`` and ``commission`` are the cost
    parts already inside it."""
    now_utc = now_utc or datetime.now(UTC)
    start = period_start(period, now_utc)
    with db.session() as s:
        rows = s.scalars(select(Trade).where(Trade.closed_at.is_not(None), Trade.closed_at >= start)).all()
        profits = [(t.symbol, t.profit or 0.0, t.r_multiple) for t in rows]
        swap = sum(t.swap or 0.0 for t in rows)
        commission = sum(t.commission or 0.0 for t in rows)
    cost = ai_cost_since(db, start)
    by_sym: dict[str, float] = {}
    for sym, profit, _ in profits:
        by_sym[sym] = by_sym.get(sym, 0) + profit
    rs = [r for _, _, r in profits if r is not None]
    n = len(profits)
    wins = sum(1 for _, p, _ in profits if p > 0)
    return {"period": period, "start": start, "trades": n, "wins": wins, "pnl": sum(p for _, p, _ in profits),
            "win_rate": wins / n if n else 0.0, "avg_r": sum(rs) / len(rs) if rs else 0.0, "by_symbol": by_sym,
            "ai_cost": cost, "swap": round(swap, 2), "commission": round(commission, 2)}


def latest_signals(db: Database, n: int = 8) -> list[dict]:
    with db.session() as s:
        rows = s.scalars(select(Signal).order_by(Signal.created_at.desc()).limit(n)).all()
        return [{"id": r.id, "created_at": r.created_at, "symbol": r.symbol, "direction": r.direction,
                 "rule_score": r.rule_score, "outcome": r.outcome, "reason": r.outcome_reason or ""} for r in rows]


def heartbeat_age(db: Database, now_utc: datetime | None = None) -> float | None:
    with db.session() as s:
        row = s.get(StateKV, "heartbeat")
        if not row:
            return None
        at = datetime.fromisoformat(row.value["at"])
    return ((now_utc or datetime.now(UTC)) - at).total_seconds()


def news_overview(news, now_utc: datetime | None = None, hours: int = 48) -> dict:
    """Upcoming calendar events that matter for the traded symbols (gold: USD) from 30 min ago, and the latest
    sentiment run for those currencies (gold: XAU and USD)."""
    now = now_utc or datetime.now(UTC)
    keep = news.relevant_currencies() if hasattr(news, "relevant_currencies") else None
    evs = [ev for ev in news.calendar.events if now - timedelta(minutes=30) <= ev.time <= now + timedelta(hours=hours)
           and (keep is None or ev.currency in keep)]
    snap = news.sentiment
    sentiment = None
    if snap:
        sentiment = {"at": snap.at, "headline_count": snap.headline_count,
                     "scores": {c: {"score": sc, "confidence": conf, "drivers": list(snap.drivers.get(c, []))}
                                for c, (sc, conf) in snap.scores.items() if keep is None or c in keep}}
    return {"events": [{"time": ev.time, "currency": ev.currency, "impact": ev.impact, "title": ev.title}
                       for ev in evs], "sentiment": sentiment}
